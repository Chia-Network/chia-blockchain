"""
Parallel read-ahead of the coin store pages that `CoinStore.new_block()` touches.

`new_block()` runs on the single writer connection and inserts each new coin
into B-trees keyed by random 32-byte values (`coin_name`, `puzzle_hash`).
On a large database most of the target leaf pages aren't cached, so the
writer stalls on one random read at a time. The warmer reads the same leaf
pages first, spread over its own pool of read-only connections, so the reads
run at a high queue depth and the writer finds them in the OS page cache.

Every probe does a constant amount of work per key, no matter how many rows
share a puzzle hash: it seeks to the exact entry (or insertion point) that
`new_block()` will touch and reads nothing else. Probes return a single
aggregate row, so the sqlite thread doesn't take the GIL per row.

Warming is only a cache hint, started by `CoinStore.hint_new_block()`. It
never writes and never affects validation. Stopping a warm (`close()`) stops
dispatching more chunks, waits for the in-flight chunk (a few dozen keys) to
finish on its own, and ignores later hints.

Not warmed: the table B-tree and coin_confirmed_index (new rows append at
the right edge, which is already cached), the reward coins (only a few per
block, so at most a few reads) and the hints table (written after
add_block() returns, in peak post-processing).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import logging
import sqlite3
import time
from collections import OrderedDict
from collections.abc import AsyncGenerator, Callable
from pathlib import Path
from typing import TextIO

import typing_extensions
from aiosqlite import Connection
from chia_rs import SpendBundleConditions
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint32, uint64

from chia.full_node.coin_store import (
    _COIN_NAME_INDEX,
    _FF_UNSPENT_INDEX,
    _PARENT_INDEX,
    _PUZZLE_HASH_INDEX,
    _SPENT_INDEX,
    CoinIndexLayout,
)
from chia.types.blockchain_format.coin import Coin
from chia.util.db_wrapper import manage_connection
from chia.util.task_referencer import create_referenced_task

log = logging.getLogger(__name__)

# Keys per probe query. A cold key costs about one random read, so a chunk
# takes tens of milliseconds. This bounds how long a probe holds a WAL read
# mark and how long a stop takes to take effect.
WARM_CHUNK_SIZE = 64
# Recent warms are kept by hint key so duplicate unfinished blocks, and the
# full block that follows them, reuse the warm instead of repeating it.
RECENT_WARMS_TTL = 120.0
MAX_RECENT_WARMS = 64
# Only the newest MAX_RUNNING_WARMS unfinished warms are scheduled. Older
# unfinished warms are left unscheduled (not stopped), and a repeat hint of an
# unfinished one moves it back into the newest window.
MAX_RUNNING_WARMS = 3
# Block warms with at least this many keys (dust-storm sized) are logged at
# INFO, the rest at DEBUG, so syncing doesn't log a line per block.
LOG_INFO_MIN_KEYS = 1000


@dataclasses.dataclass(frozen=True)
class CoinWarmKeys:
    """
    The sorted, de-duplicated keys whose index entries `new_block()` will
    write for a set of spends
    """

    addition_ids: list[bytes32]
    addition_puzzle_hashes: list[bytes32]
    # puzzle hashes of additions stored with spent_index = -1 (same puzzle
    # hash and amount as their parent), which go into the ff unspent index
    ff_puzzle_hashes: list[bytes32]
    # spent coins that create coins (the new coins' coin_parent)
    parent_ids: list[bytes32]
    removal_ids: list[bytes32]

    @classmethod
    def from_conds(cls, conds: SpendBundleConditions) -> CoinWarmKeys:
        # this mirrors ForkInfo.include_spends()
        addition_ids: set[bytes32] = set()
        addition_puzzle_hashes: set[bytes32] = set()
        ff_puzzle_hashes: set[bytes32] = set()
        parent_ids: set[bytes32] = set()
        removal_ids: set[bytes32] = set()
        for spend in conds.spends:
            spend_coin_id = bytes32(spend.coin_id)
            removal_ids.add(spend_coin_id)
            create_coin = spend.create_coin
            if len(create_coin) == 0:
                continue
            parent_ids.add(spend_coin_id)
            # each attribute access converts from rust, so read them once
            spend_puzzle_hash = spend.puzzle_hash
            spend_amount = spend.coin_amount
            for puzzle_hash, amount, _ in create_coin:
                addition_ids.add(Coin(spend_coin_id, puzzle_hash, uint64(amount)).name())
                addition_puzzle_hashes.add(puzzle_hash)
                if puzzle_hash == spend_puzzle_hash and amount == spend_amount:
                    ff_puzzle_hashes.add(puzzle_hash)
        return cls(
            addition_ids=sorted(addition_ids),
            addition_puzzle_hashes=sorted(addition_puzzle_hashes),
            ff_puzzle_hashes=sorted(ff_puzzle_hashes),
            parent_ids=sorted(parent_ids),
            removal_ids=sorted(removal_ids),
        )


# A probe query and its parameters
_Probe = tuple[str, list[bytes32]]


@functools.cache
def _coin_name_probe(count: int) -> str:
    # The insert seeks to the same leaf to place (and uniqueness check) each
    # new coin_name. COUNT over a covering index never reads the table.
    return (
        f"SELECT count(*) FROM coin_record INDEXED BY {_COIN_NAME_INDEX} WHERE coin_name IN ({','.join(['?'] * count)})"
    )


@functools.cache
def _last_entry_probe(index: str, column: str, count: int, *, ff_unspent: bool = False) -> str:
    # A new row gets the largest rowid, so its (column, rowid) index entry
    # goes right after the last existing entry for that key. "ORDER BY rowid
    # DESC LIMIT 1" is one seek to that entry, however many rows share the
    # key. A plain "WHERE column IN (...)" would scan them all instead.
    spent_filter = " AND spent_index = -1" if ff_unspent else ""
    return (
        f"WITH k(v) AS (VALUES {','.join(['(?)'] * count)}) "
        f"SELECT count((SELECT rowid FROM coin_record INDEXED BY {index} "
        f"WHERE {column} = k.v{spent_filter} ORDER BY rowid DESC LIMIT 1)) FROM k"
    )


@functools.cache
def _removal_probe(layout: CoinIndexLayout, count: int) -> str:
    # Marking a coin spent reads its table row (spent_index isn't in the
    # coin_name index), then moves its entry in every index that has
    # spent_index as a column or in its WHERE clause. Those entries are
    # found by seeking on (key, rowid), one seek each.
    columns = ["count(*)", "max(c.spent_index)"]
    if layout.ff_unspent:
        columns.append(
            "sum(CASE WHEN c.spent_index = -1 THEN EXISTS ("
            f"SELECT 1 FROM coin_record AS f INDEXED BY {_FF_UNSPENT_INDEX} "
            "WHERE f.puzzle_hash = c.puzzle_hash AND f.spent_index = -1 AND f.rowid = c.rowid) END)"
        )
    if layout.full_spent:
        columns.append(
            "sum(EXISTS ("
            f"SELECT 1 FROM coin_record AS s INDEXED BY {_SPENT_INDEX} "
            "WHERE s.spent_index = c.spent_index AND s.rowid = c.rowid))"
        )
    return (
        f"SELECT {', '.join(columns)} FROM coin_record AS c INDEXED BY {_COIN_NAME_INDEX} "
        f"WHERE c.coin_name IN ({','.join(['?'] * count)})"
    )


def warm_probes(layout: CoinIndexLayout, keys: CoinWarmKeys, chunk_size: int = WARM_CHUNK_SIZE) -> list[_Probe]:
    """
    The probe queries that read every page `new_block()` will touch for
    `keys`, in chunks of at most `chunk_size` sorted keys
    """
    probes: list[_Probe] = []

    def add(make_sql: Callable[[int], str], values: list[bytes32]) -> None:
        for start in range(0, len(values), chunk_size):
            chunk = values[start : start + chunk_size]
            probes.append((make_sql(len(chunk)), chunk))

    add(_coin_name_probe, keys.addition_ids)
    add(functools.partial(_last_entry_probe, _PUZZLE_HASH_INDEX, "puzzle_hash"), keys.addition_puzzle_hashes)
    if layout.ff_unspent:
        add(
            functools.partial(_last_entry_probe, _FF_UNSPENT_INDEX, "puzzle_hash", ff_unspent=True),
            keys.ff_puzzle_hashes,
        )
    if layout.coin_parent:
        add(functools.partial(_last_entry_probe, _PARENT_INDEX, "coin_parent"), keys.parent_ids)
    add(functools.partial(_removal_probe, layout), keys.removal_ids)
    return probes


_WARM_CACHE_SIZE_KIB = 512


@dataclasses.dataclass(eq=False)
class _WarmJob:
    key: tuple[bytes32, bytes32]
    # the block's spent coin ids. new_block() finds the block's warm by them
    removal_ids: frozenset[bytes32]
    probes: list[_Probe]
    next_probe: int = 0
    started: float = dataclasses.field(default_factory=time.monotonic)
    finished: float | None = None
    failed: bool = False
    names: int = 0
    puzzle_hashes: int = 0
    chunks_total: int = 0
    chunks_done: int = 0

    @property
    def done(self) -> bool:
        return self.finished is not None

    @property
    def complete(self) -> bool:
        return self.done and not self.failed and 0 < self.chunks_total == self.chunks_done

    def elapsed(self) -> float:
        return (time.monotonic() if self.finished is None else self.finished) - self.started


@typing_extensions.final
@dataclasses.dataclass
class CoinStoreWarmer:
    """
    Warms the coin store pages of hinted blocks in the background, using its
    own read-only connections. Owned by `CoinStore`, which closes it (stopping
    its workers) before those connections are closed.
    """

    layout: CoinIndexLayout
    _connections: list[Connection]
    chunk_size: int = WARM_CHUNK_SIZE
    recent_ttl: float = RECENT_WARMS_TTL
    max_recent: int = MAX_RECENT_WARMS
    max_running: int = MAX_RUNNING_WARMS
    # ordered by recency (insertion or the last repeat hint of an unfinished
    # job), oldest first. TTL expiry is by `started`, regardless of order.
    _recent: OrderedDict[tuple[bytes32, bytes32], _WarmJob] = dataclasses.field(default_factory=OrderedDict)
    _workers: list[asyncio.Task[None]] = dataclasses.field(default_factory=list)
    _work_event: asyncio.Event = dataclasses.field(default_factory=asyncio.Event)
    _closed: bool = False

    @classmethod
    @contextlib.asynccontextmanager
    async def managed(
        cls,
        db_path: Path,
        readers: int,
        layout: CoinIndexLayout,
        *,
        log_file: TextIO | None = None,
        log_path: Path | None = None,
        chunk_size: int = WARM_CHUNK_SIZE,
        recent_ttl: float = RECENT_WARMS_TTL,
        max_recent: int = MAX_RECENT_WARMS,
        max_running: int = MAX_RUNNING_WARMS,
    ) -> AsyncGenerator[CoinStoreWarmer, None]:
        """Open `readers` read-only connections, run their workers, and close both on exit"""
        if readers < 1:
            raise ValueError("CoinStoreWarmer needs at least one reader")
        if log_file is not None and log_path is not None:
            raise ValueError("pass either log_file or log_path, not both")
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        async with contextlib.AsyncExitStack() as stack:
            if log_path is not None:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_file = stack.enter_context(log_path.open("a", encoding="utf-8"))
            connections: list[Connection] = []
            for index in range(readers):
                connection = await stack.enter_async_context(
                    manage_connection(uri, uri=True, log_file=log_file, name=f"warm-{index}")
                )
                await (await connection.execute("PRAGMA query_only = ON")).close()
                await (await connection.execute(f"PRAGMA cache_size = -{_WARM_CACHE_SIZE_KIB}")).close()
                await (await connection.execute("PRAGMA temp_store = MEMORY")).close()
                connections.append(connection)
            warmer = cls(
                layout=layout,
                _connections=connections,
                chunk_size=chunk_size,
                recent_ttl=recent_ttl,
                max_recent=max_recent,
                max_running=max_running,
            )
            warmer._start()
            try:
                yield warmer
            finally:
                await warmer.close()

    def _start(self) -> None:
        self._workers = [
            create_referenced_task(self._worker(connection), name="coin_store_warm") for connection in self._connections
        ]

    def _prune(self, now: float) -> None:
        for key, job in list(self._recent.items()):
            if now - job.started > self.recent_ttl:
                del self._recent[key]

    def warm(self, conds: SpendBundleConditions, key: tuple[bytes32, bytes32]) -> None:
        """Start warming for a block, unless its key is already recent"""
        if self._closed or len(conds.spends) == 0:
            return
        now = time.monotonic()
        self._prune(now)
        if key in self._recent:
            job = self._recent[key]
            if not job.done and job.next_probe < job.chunks_total:
                self._recent.move_to_end(key)
                self._work_event.set()
            return
        keys = CoinWarmKeys.from_conds(conds)
        probes = warm_probes(self.layout, keys, self.chunk_size)
        job = _WarmJob(
            key=key,
            removal_ids=frozenset(keys.removal_ids),
            probes=probes,
            started=now,
            names=len(keys.addition_ids) + len(keys.removal_ids),
            puzzle_hashes=len(keys.addition_puzzle_hashes),
            chunks_total=len(probes),
        )
        self._recent[key] = job
        while len(self._recent) > self.max_recent:
            self._recent.popitem(last=False)
        if len(probes) == 0:
            job.finished = now
            job.probes = []
            self._log_finished(job)
        self._work_event.set()

    def note_new_block(self, height: uint32, removals: list[bytes32]) -> None:
        """Record whether the block being written had a warm that had already finished"""
        now = time.monotonic()
        self._prune(now)
        removed = frozenset(removals)
        job: _WarmJob | None = None
        if len(removed) > 0:
            for candidate in reversed(self._recent.values()):
                if candidate.removal_ids == removed:
                    job = candidate
                    break
        large = job is not None and job.names + job.puzzle_hashes >= LOG_INFO_MIN_KEYS
        log.log(
            logging.INFO if large else logging.DEBUG,
            "coin store warm at new_block: height=%d hinted=%s complete=%s warm_s=%.3f names=%d phs=%d chunks=%d/%d",
            height,
            job is not None,
            job.complete if job is not None else False,
            job.elapsed() if job is not None else 0.0,
            job.names if job is not None else 0,
            job.puzzle_hashes if job is not None else 0,
            job.chunks_done if job is not None else 0,
            job.chunks_total if job is not None else 0,
        )

    async def close(self) -> None:
        """Stop all warms and wait for their in-flight chunks to finish. Later hints are ignored"""
        self._closed = True
        self._work_event.set()
        workers = self._workers
        self._workers = []
        cancelled = False
        if len(workers) > 0:
            waiter = asyncio.gather(*workers, return_exceptions=True)
            while not waiter.done():
                try:
                    await asyncio.shield(waiter)
                except asyncio.CancelledError:
                    cancelled = True
            for result in waiter.result():
                if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                    log.error(
                        "coin store warm worker failed",
                        exc_info=(type(result), result, result.__traceback__),
                    )
        self._recent.clear()
        if cancelled:
            raise asyncio.CancelledError

    def _next_job(self) -> _WarmJob | None:
        if self.max_running < 1 or len(self._recent) == 0:
            return None
        unfinished = [job for job in self._recent.values() if job.next_probe < job.chunks_total]
        newest = unfinished[-self.max_running :]
        if len(newest) == 0:
            return None
        return newest[-1]

    def _log_finished(self, job: _WarmJob) -> None:
        large = job.names + job.puzzle_hashes >= LOG_INFO_MIN_KEYS
        log.log(
            logging.INFO if large else logging.DEBUG,
            "coin store warm finished: complete=%s warm_s=%.3f names=%d phs=%d chunks=%d/%d%s",
            job.complete,
            job.elapsed(),
            job.names,
            job.puzzle_hashes,
            job.chunks_done,
            job.chunks_total,
            " failed=True" if job.failed else "",
        )

    def _drop(self, job: _WarmJob) -> None:
        if self._recent.get(job.key) is job:
            del self._recent[job.key]
            self._work_event.set()

    def _fail(self, job: _WarmJob, error: BaseException) -> None:
        if isinstance(error, sqlite3.Error):
            if not job.failed:
                log.warning("coin store warm query failed, dropping this warm: %s", error)
        else:
            log.error("coin store warm failed", exc_info=(type(error), error, error.__traceback__))
        job.failed = True
        if job.finished is None:
            job.finished = time.monotonic()
        self._drop(job)

    async def _worker(self, connection: Connection) -> None:
        while not self._closed:
            self._work_event.clear()
            try:
                job = self._next_job()
                if job is None:
                    await self._work_event.wait()
                    continue
                sql, params = job.probes[job.next_probe]
                job.next_probe += 1
                try:
                    await connection.execute_fetchall(sql, params)
                except sqlite3.Error as error:
                    self._fail(job, error)
                    continue
                except Exception as error:
                    self._fail(job, error)
                    continue
                job.chunks_done += 1
                if not job.failed and job.finished is None and job.chunks_done == job.chunks_total:
                    job.finished = time.monotonic()
                    job.probes = []
                    self._log_finished(job)
            except Exception:
                # don't let an unexpected error kill this worker, and don't
                # spin if it is persistent
                log.exception("coin store warm worker error")
                await asyncio.sleep(0.1)
