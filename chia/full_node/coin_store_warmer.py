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

Warming is only a cache hint. It never writes, never affects validation, and
is never cancelled mid-query: stopping a warm only stops dispatching more
chunks, and the in-flight chunk (a few dozen keys) finishes on its own.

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
from collections.abc import AsyncGenerator, Callable, Iterator
from typing import TYPE_CHECKING, ClassVar, cast

import anyio
import typing_extensions
from chia_rs import FullBlock, SpendBundleConditions, TransactionsInfo, UnfinishedBlock
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint64

from chia.consensus.coin_store_protocol import CoinStoreWarm, CoinStoreWarmerProtocol
from chia.types.blockchain_format.coin import Coin
from chia.util.db_wrapper import DBWrapper2
from chia.util.task_referencer import create_referenced_task

log = logging.getLogger(__name__)

# Keys per probe query. A cold key costs about one random read, so a chunk
# takes tens of milliseconds. This bounds how long a probe holds a WAL read
# mark and how long a stop takes to take effect.
WARM_CHUNK_SIZE = 64
# How long add_block() waits for its warm, measured from when the warm starts.
DEFAULT_WARM_DEADLINE = 1.5
# Recent warms are kept by generator so duplicate unfinished blocks, and the
# full block that follows them, reuse the warm instead of repeating it.
RECENT_WARMS_TTL = 120.0
MAX_RECENT_WARMS = 64
# Background (unfinished block) warms allowed at once. More candidates than
# this are skipped; the full block still gets its own warm.
MAX_BACKGROUND_WARMS = 2
# Block warms with at least this many keys (dust-storm sized) are logged at
# INFO, the rest at DEBUG, so syncing doesn't log a line per block.
LOG_INFO_MIN_KEYS = 1000

# (generator_root, generator_refs_root): the same generator and refs always
# produce the same additions and removals.
WarmKey = tuple[bytes32, bytes32]

_COIN_NAME_INDEX = "sqlite_autoindex_coin_record_1"
_PUZZLE_HASH_INDEX = "coin_puzzle_hash"
_FF_UNSPENT_INDEX = "coin_record_ph_ff_unspent_idx"
_PARENT_INDEX = "coin_parent_index"
_SPENT_INDEX = "coin_spent_index"


def _warm_key(transactions_info: TransactionsInfo | None) -> WarmKey | None:
    if transactions_info is None:
        return None
    return transactions_info.generator_root, transactions_info.generator_refs_root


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
    async def read(cls, db_wrapper: DBWrapper2) -> CoinIndexLayout | None:
        """Returns None if the coin_record table lacks the indexes the probes need"""
        # A real read of sqlite_master, not PRAGMA index_list: the PRAGMA uses
        # the connection's cached schema, which predates indexes created
        # after the warm readers were opened (e.g. by CoinStore.create)
        async with db_wrapper.warm_reader() as conn:
            rows = await conn.execute_fetchall(
                "SELECT name, sql FROM sqlite_master WHERE type = 'index' AND tbl_name = 'coin_record'"
            )
        # automatic (constraint) indexes have no sql and are never partial
        partial = {row[0]: row[1] is not None and " where " in " ".join(row[1].lower().split()) for row in rows}
        if _COIN_NAME_INDEX not in partial or _PUZZLE_HASH_INDEX not in partial:
            return None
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
    source: str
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

    def stop(self) -> None:
        # a finished warm stays reusable
        if not self.done:
            self.stopped = True

    def elapsed(self) -> float:
        return (time.monotonic() if self.finished is None else self.finished) - self.started


@typing_extensions.final
@dataclasses.dataclass
class _BlockWarm:
    if TYPE_CHECKING:
        _protocol_check: ClassVar[CoinStoreWarm] = cast("_BlockWarm", None)

    _job: _WarmJob
    _height: int
    # True if this reuses a warm started for an unfinished block
    _warm_hit: bool
    # monotonic time after which wait() stops waiting
    _deadline: float
    _waited: bool = False

    async def wait(self) -> None:
        if self._waited:
            return
        self._waited = True
        job = self._job
        assert job.task is not None
        wait_start = time.monotonic()
        remaining = self._deadline - wait_start
        if not job.task.done() and remaining > 0:
            # asyncio.wait() doesn't cancel the task on timeout
            await asyncio.wait([job.task], timeout=remaining)
        deadline_hit = not job.task.done()
        if deadline_hit:
            # don't compete with the writer for the rest
            job.stop()
        large = job.names + job.puzzle_hashes >= LOG_INFO_MIN_KEYS
        log.log(
            logging.INFO if large or deadline_hit or job.failed else logging.DEBUG,
            "coin store warm: height=%d warm_hit=%s warm_s=%.3f wait_s=%.3f names=%d phs=%d chunks=%d/%d "
            "deadline_hit=%s%s",
            self._height,
            self._warm_hit,
            job.elapsed(),
            time.monotonic() - wait_start,
            job.names,
            job.puzzle_hashes,
            job.chunks_done,
            job.chunks_total,
            deadline_hit,
            " failed=True" if job.failed else "",
        )

    def stop(self) -> None:
        # a reused warm may still serve another block with the same generator
        if not self._warm_hit:
            self._job.stop()


@typing_extensions.final
@dataclasses.dataclass
class CoinStoreWarmer:
    """
    Warms the coin store for blocks (S1, awaited by add_block() up to a
    deadline) and for unfinished blocks (S2, in the background), using the
    db_wrapper's warm readers. A no-op if the db_wrapper has none.
    """

    if TYPE_CHECKING:
        _protocol_check: ClassVar[CoinStoreWarmerProtocol] = cast("CoinStoreWarmer", None)

    db_wrapper: DBWrapper2
    # None when warming is disabled
    layout: CoinIndexLayout | None
    deadline: float = DEFAULT_WARM_DEADLINE
    chunk_size: int = WARM_CHUNK_SIZE
    recent_ttl: float = RECENT_WARMS_TTL
    max_recent: int = MAX_RECENT_WARMS
    max_background: int = MAX_BACKGROUND_WARMS
    _recent: OrderedDict[WarmKey, _WarmJob] = dataclasses.field(default_factory=OrderedDict)
    _in_flight: set[_WarmJob] = dataclasses.field(default_factory=set)
    _closed: bool = False

    @classmethod
    async def create(cls, db_wrapper: DBWrapper2, *, deadline: float = DEFAULT_WARM_DEADLINE) -> CoinStoreWarmer:
        layout: CoinIndexLayout | None = None
        if db_wrapper.warm_reader_count == 0:
            log.info("coin store warming disabled: no warm readers (in-memory database or db_warm_readers is 0)")
        else:
            layout = await CoinIndexLayout.read(db_wrapper)
            if layout is None:
                log.warning("coin store warming disabled: coin_record indexes not found")
            else:
                log.info(
                    "coin store warming enabled: warm_readers=%d deadline=%.2fs %s",
                    db_wrapper.warm_reader_count,
                    deadline,
                    layout,
                )
        return cls(db_wrapper, layout, deadline=deadline)

    @classmethod
    @contextlib.asynccontextmanager
    async def managed(
        cls, db_wrapper: DBWrapper2, *, deadline: float = DEFAULT_WARM_DEADLINE
    ) -> AsyncGenerator[CoinStoreWarmer, None]:
        self = await cls.create(db_wrapper, deadline=deadline)
        try:
            yield self
        finally:
            await self.close()

    @property
    def enabled(self) -> bool:
        return self.layout is not None and not self._closed

    def warm_block(self, block: FullBlock, conds: SpendBundleConditions) -> CoinStoreWarm | None:
        if not self.enabled or len(conds.spends) == 0:
            return None
        now = time.monotonic()
        key = _warm_key(block.transactions_info)
        job = self._reusable_job(key, now)
        warm_hit = job is not None
        if job is None:
            job = self._start(key, "block", conds)
        return _BlockWarm(job, block.height, warm_hit, now + self.deadline)

    def prewarm_unfinished_block(self, block: UnfinishedBlock, conds: SpendBundleConditions) -> None:
        if not self.enabled or len(conds.spends) == 0:
            return
        key = _warm_key(block.transactions_info)
        if key is None or self._reusable_job(key, time.monotonic()) is not None:
            return
        background = sum(1 for job in self._in_flight if job.source == "unfinished_block")
        if background >= self.max_background:
            log.debug("coin store warm: skipping unfinished block, %d background warms in flight", background)
            return
        self._start(key, "unfinished_block", conds)

    def stop_all(self) -> None:
        for job in self._in_flight:
            job.stop()

    async def close(self) -> None:
        """Stop all warms and wait for their in-flight chunks to finish"""
        self._closed = True
        self.stop_all()
        tasks = [job.task for job in self._in_flight if job.task is not None]
        if len(tasks) > 0:
            with anyio.CancelScope(shield=True):
                await asyncio.wait(tasks)
        self._recent.clear()

    def _reusable_job(self, key: WarmKey | None, now: float) -> _WarmJob | None:
        while len(self._recent) > 0:
            oldest = next(iter(self._recent.values()))
            if now - oldest.started <= self.recent_ttl:
                break
            self._recent.popitem(last=False)
        if key is None:
            return None
        job = self._recent.get(key)
        if job is None or job.stopped or job.failed:
            return None
        # in flight, or finished every chunk
        return job

    def _start(self, key: WarmKey | None, source: str, conds: SpendBundleConditions) -> _WarmJob:
        job = _WarmJob(source)
        job.task = create_referenced_task(self._run(job, conds), name=f"coin_store_warm_{source}")
        self._in_flight.add(job)
        if key is not None:
            self._recent[key] = job
            self._recent.move_to_end(key)
            while len(self._recent) > self.max_recent:
                self._recent.popitem(last=False)
        return job

    async def _run(self, job: _WarmJob, conds: SpendBundleConditions) -> None:
        assert self.layout is not None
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
            self._in_flight.discard(job)
            if job.source != "block":
                log.debug(
                    "coin store warm (%s): warm_s=%.3f names=%d phs=%d chunks=%d/%d stopped=%s failed=%s",
                    job.source,
                    job.elapsed(),
                    job.names,
                    job.puzzle_hashes,
                    job.chunks_done,
                    job.chunks_total,
                    job.stopped,
                    job.failed,
                )

    async def _worker(self, job: _WarmJob, chunks: Iterator[_Probe]) -> None:
        try:
            await self._run_chunks(job, chunks)
        except BaseException:
            # let the other workers stop at their next chunk
            job.stop()
            raise

    async def _run_chunks(self, job: _WarmJob, chunks: Iterator[_Probe]) -> None:
        for sql, params in chunks:
            if job.stopped:
                return
            async with self.db_wrapper.warm_reader() as conn:
                # we may have waited for the connection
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
