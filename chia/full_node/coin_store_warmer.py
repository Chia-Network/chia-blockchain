"""
Parallel read-ahead of the coin store pages that `CoinStore.new_block()` touches.

`new_block()` runs on the single writer connection and inserts each new coin
into B-trees keyed by random 32-byte values (`coin_name`, `puzzle_hash`).
On a large database most of the target leaf pages aren't cached, so the
writer stalls on one random read at a time. The warmer reads the same leaf
pages first, spread over a dedicated pool of read-only connections
(`DBWrapper2.warm_reader()`), so the reads run at a high queue depth and
the writer finds them in the OS page cache.

Every probe does a constant amount of work per key, no matter how many rows
share a puzzle hash: it seeks to the exact entry (or insertion point) that
`new_block()` will touch and reads nothing else. Probes return a single
aggregate row, so the sqlite thread doesn't take the GIL per row.

Warming is only a cache hint, started by `CoinStore.hint_new_block()`. It
never writes, never affects validation, and is never cancelled mid-query:
stopping a warm only stops dispatching more chunks, and the in-flight chunk (a
few dozen keys) finishes on its own.

Not warmed: the table B-tree and coin_confirmed_index (new rows append at
the right edge, which is already cached), the reward coins (only a few per
block, so at most a few reads) and the hints table (written after
add_block() returns, in peak post-processing).
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import logging
import sqlite3
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator

import anyio
import typing_extensions
from aiosqlite import Connection
from chia_rs import SpendBundleConditions
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint32, uint64

from chia.consensus.coin_store_protocol import NewBlockHintKey
from chia.types.blockchain_format.coin import Coin
from chia.util.db_wrapper import DBWrapper2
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
# Warms running at once. A new hint stops the oldest beyond this, since the
# newest block is the one most likely to be written next.
MAX_RUNNING_WARMS = 3
# Block warms with at least this many keys (dust-storm sized) are logged at
# INFO, the rest at DEBUG, so syncing doesn't log a line per block.
LOG_INFO_MIN_KEYS = 1000

_COIN_NAME_INDEX = "sqlite_autoindex_coin_record_1"
_PUZZLE_HASH_INDEX = "coin_puzzle_hash"
_FF_UNSPENT_INDEX = "coin_record_ph_ff_unspent_idx"
_PARENT_INDEX = "coin_parent_index"
_SPENT_INDEX = "coin_spent_index"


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


@dataclasses.dataclass(frozen=True)
class CoinIndexLayout:
    """The coin_record indexes, as they exist in this database"""

    # coin_record_ph_ff_unspent_idx only exists in databases created since it was added
    ff_unspent: bool
    # the legacy coin_parent_index (dropped from newer databases)
    coin_parent: bool
    # legacy databases have a full coin_spent_index. Newer ones make it
    # partial (spent_index > 0), so it holds no entries for unspent coins
    full_spent: bool

    @classmethod
    async def read(cls, conn: Connection) -> CoinIndexLayout:
        rows = await conn.execute_fetchall(
            "SELECT name, sql FROM sqlite_master WHERE type = 'index' AND tbl_name = 'coin_record'"
        )
        # automatic (constraint) indexes have no sql and are never partial
        partial = {row[0]: row[1] is not None and " where " in " ".join(row[1].lower().split()) for row in rows}
        return cls(
            ff_unspent=_FF_UNSPENT_INDEX in partial,
            coin_parent=_PARENT_INDEX in partial,
            full_spent=partial.get(_SPENT_INDEX) is False,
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


@dataclasses.dataclass(eq=False)
class _WarmJob:
    key: NewBlockHintKey
    # the block's first spend. new_block() finds the block's warm by it
    first_removal: bytes32
    started: float = dataclasses.field(default_factory=time.monotonic)
    finished: float | None = None
    task: asyncio.Task[None] | None = None
    # set to stop dispatching chunks. In-flight chunks are never cancelled
    stopped: bool = False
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

    @property
    def reusable(self) -> bool:
        # still running, or finished every chunk
        return self.complete or not (self.done or self.stopped)

    def stop(self) -> None:
        # a finished warm stays reusable
        if not self.done:
            self.stopped = True

    def elapsed(self) -> float:
        return (time.monotonic() if self.finished is None else self.finished) - self.started


@typing_extensions.final
@dataclasses.dataclass
class CoinStoreWarmer:
    """
    Warms the coin store pages of hinted blocks in the background, using the
    db_wrapper's warm readers. Owned by `CoinStore`, which closes it before
    the db_wrapper closes those readers.
    """

    db_wrapper: DBWrapper2
    layout: CoinIndexLayout
    chunk_size: int = WARM_CHUNK_SIZE
    recent_ttl: float = RECENT_WARMS_TTL
    max_recent: int = MAX_RECENT_WARMS
    max_running: int = MAX_RUNNING_WARMS
    _recent: OrderedDict[NewBlockHintKey, _WarmJob] = dataclasses.field(default_factory=OrderedDict)
    # oldest first
    _in_flight: list[_WarmJob] = dataclasses.field(default_factory=list)
    _closed: bool = False

    def warm(self, conds: SpendBundleConditions, key: NewBlockHintKey) -> None:
        """Start warming for a block, unless it's already warm or being warmed"""
        if self._closed or len(conds.spends) == 0:
            return
        now = time.monotonic()
        while len(self._recent) > 0 and now - next(iter(self._recent.values())).started > self.recent_ttl:
            self._recent.popitem(last=False)
        job = self._recent.get(key)
        if job is not None and job.reusable:
            return
        running = [other for other in self._in_flight if not other.stopped]
        for stale in running[: max(0, len(running) - self.max_running + 1)]:
            stale.stop()
        job = _WarmJob(key, bytes32(conds.spends[0].coin_id))
        job.task = create_referenced_task(self._run(job, conds), name="coin_store_warm")
        self._in_flight.append(job)
        self._recent[key] = job
        self._recent.move_to_end(key)
        while len(self._recent) > self.max_recent:
            self._recent.popitem(last=False)

    def block_written(self, height: uint32, removals: list[bytes32]) -> None:
        """
        `new_block()` wrote a block with these removals. Stops its warm, and
        those of competing blocks that spend the same coin.
        """
        if len(self._recent) == 0 or len(removals) == 0:
            return
        removed = set(removals)
        for job in [job for job in self._recent.values() if job.first_removal in removed]:
            del self._recent[job.key]
            job.stop()
            large = job.names + job.puzzle_hashes >= LOG_INFO_MIN_KEYS
            log.log(
                logging.INFO if large or job.failed else logging.DEBUG,
                "coin store warm: height=%d complete=%s warm_s=%.3f names=%d phs=%d chunks=%d/%d%s",
                height,
                job.complete,
                job.elapsed(),
                job.names,
                job.puzzle_hashes,
                job.chunks_done,
                job.chunks_total,
                " failed=True" if job.failed else "",
            )

    async def close(self) -> None:
        """Stop all warms and wait for their in-flight chunks to finish. Later hints are ignored"""
        self._closed = True
        for job in self._in_flight:
            job.stop()
        tasks = [job.task for job in self._in_flight if job.task is not None]
        if len(tasks) > 0:
            with anyio.CancelScope(shield=True):
                await asyncio.wait(tasks)
        self._recent.clear()

    async def _run(self, job: _WarmJob, conds: SpendBundleConditions) -> None:
        try:
            if job.stopped:
                return
            keys = CoinWarmKeys.from_conds(conds)
            probes = warm_probes(self.layout, keys, self.chunk_size)
            job.names = len(keys.addition_ids) + len(keys.removal_ids)
            job.puzzle_hashes = len(keys.addition_puzzle_hashes)
            job.chunks_total = len(probes)
            # workers share one iterator, so each chunk runs exactly once
            chunks = iter(probes)
            workers = min(self.db_wrapper.warm_reader_count, len(probes))
            # wait for every worker, even if one fails, so none outlives the job
            results = await asyncio.gather(*(self._worker(job, chunks) for _ in range(workers)), return_exceptions=True)
            errors = [result for result in results if isinstance(result, BaseException)]
            if len(errors) > 0:
                raise errors[0]
        except Exception:
            job.failed = True
            log.exception("coin store warm failed")
        finally:
            job.finished = time.monotonic()
            self._in_flight.remove(job)

    async def _worker(self, job: _WarmJob, chunks: Iterator[_Probe]) -> None:
        try:
            await self._run_chunks(job, chunks)
        except BaseException:
            # let the other workers stop at their next chunk
            job.stop()
            raise

    async def _run_chunks(self, job: _WarmJob, chunks: Iterator[_Probe]) -> None:
        for sql, params in chunks:
            async with self.db_wrapper.warm_reader() as conn:
                # checked once we have the connection, since we may have waited for it
                if job.stopped:
                    return
                try:
                    await conn.execute_fetchall(sql, params)
                except sqlite3.Error as e:
                    if not job.failed:
                        log.warning("coin store warm query failed, stopping this warm: %s", e)
                    job.failed = True
                    job.stop()
                    return
            job.chunks_done += 1
