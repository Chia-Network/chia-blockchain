from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
import time
from collections.abc import AsyncGenerator, Generator
from pathlib import Path

import pytest
from chia_rs import FullBlock, SpendBundleConditions, SpendConditions, UnfinishedBlock
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint64

from chia._tests.blockchain.blockchain_test_utils import _validate_and_add_block
from chia._tests.util.time_out_assert import time_out_assert
from chia.consensus.block_height_map import BlockHeightMap
from chia.consensus.blockchain import Blockchain
from chia.full_node.block_store import BlockStore
from chia.full_node.coin_store import CoinStore
from chia.full_node.coin_store_warmer import (
    LOG_INFO_MIN_KEYS,
    CoinIndexLayout,
    CoinStoreWarmer,
    CoinWarmKeys,
    _BlockWarm,
    _WarmJob,
    warm_probes,
)
from chia.simulator.block_tools import BlockTools, make_unfinished_block
from chia.simulator.wallet_tools import WalletTool
from chia.types.blockchain_format.coin import Coin
from chia.util.db_wrapper import DBWrapper2, generate_in_memory_db_uri
from chia.util.hash import std_hash
from chia.util.inline_executor import InlineExecutor
from chia.util.task_referencer import create_referenced_task

HEAVY_ROWS = 50_000

LEGACY_SCHEMA = """
CREATE TABLE coin_record(coin_name blob PRIMARY KEY, confirmed_index bigint, spent_index bigint, coinbase int,
    puzzle_hash blob, coin_parent blob, amount blob, timestamp bigint);
CREATE INDEX coin_confirmed_index on coin_record(confirmed_index);
CREATE INDEX coin_spent_index on coin_record(spent_index);
CREATE INDEX coin_puzzle_hash on coin_record(puzzle_hash);
CREATE INDEX coin_parent_index on coin_record(coin_parent);
"""

FF_INDEX = "CREATE INDEX coin_record_ph_ff_unspent_idx ON coin_record(puzzle_hash, spent_index) WHERE spent_index = -1"

ALL_INDEXES = CoinIndexLayout(ff_unspent=True, coin_parent=True, full_spent=True)


def _h(label: str, i: int = 0) -> bytes32:
    return std_hash(label.encode() + i.to_bytes(4, "big"))


HEAVY_PH = _h("heavy-ph")
HEAVY_PARENT = _h("heavy-parent")


def _make_conds(spends: list[tuple[bytes32, bytes32, int, list[tuple[bytes32, int]]]]) -> SpendBundleConditions:
    """spends: (coin_id, puzzle_hash, amount, [(puzzle_hash, amount), ...])"""
    return SpendBundleConditions(
        [
            SpendConditions(
                coin_id,
                bytes32.zeros,  # parent_id
                puzzle_hash,
                uint64(amount),
                None,  # height_relative
                None,  # seconds_relative
                None,  # before_height_relative
                None,  # before_seconds_relative
                None,  # birth_height
                None,  # birth_seconds
                [(ph, uint64(amt), None) for ph, amt in create_coin],
                [],  # agg_sig_me
                [],  # agg_sig_parent
                [],  # agg_sig_puzzle
                [],  # agg_sig_amount
                [],  # agg_sig_puzzle_amount
                [],  # agg_sig_parent_amount
                [],  # agg_sig_parent_puzzle
                0,  # flags
                execution_cost=0,
                condition_cost=0,
                atom_count=0,
                pair_count=0,
                fingerprint=b"",
            )
            for coin_id, puzzle_hash, amount, create_coin in spends
        ],
        0,  # reserve_fee
        0,  # height_absolute
        0,  # seconds_absolute
        None,  # before_height_absolute
        None,  # before_seconds_absolute
        [],  # agg_sig_unsafe
        0,  # cost
        0,  # removal_amount
        0,  # addition_amount
        True,  # validated_signature
        0,  # execution_cost
        0,  # condition_cost
        0,  # num_atoms
        0,  # num_pairs
        0,  # heap_size
        0,  # peak_atoms
        0,  # peak_pairs
    )


def _dust_conds(seed: str, spends: int = 4, outputs: int = 50) -> SpendBundleConditions:
    """A dust-storm shaped block: few spends, many outputs, some to a heavy puzzle hash"""
    return _make_conds(
        [
            (
                _h(f"{seed}-spend", s),
                HEAVY_PH,
                1000,
                [(HEAVY_PH if o % 5 == 0 else _h(f"{seed}-ph", s * outputs + o), 1) for o in range(outputs)]
                + [(HEAVY_PH, 1000)],  # same puzzle hash and amount as the parent: spent_index = -1
            )
            for s in range(spends)
        ]
    )


def _create_heavy_db(path: Path, *, legacy: bool) -> list[bytes32]:
    """
    A coin_record table with HEAVY_ROWS unspent (spent_index = -1) rows that
    share one puzzle hash and one parent, plus one light row. Returns the
    coin names of the heavy rows.
    """
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(LEGACY_SCHEMA)
        conn.execute(FF_INDEX)
        if not legacy:
            conn.execute("DROP INDEX coin_spent_index")
            conn.execute("DROP INDEX coin_parent_index")
            conn.execute("CREATE INDEX coin_spent_index on coin_record(spent_index) WHERE spent_index>0")
        names = [_h("heavy-coin", i) for i in range(HEAVY_ROWS)]
        conn.executemany(
            "INSERT INTO coin_record VALUES(?, ?, -1, 0, ?, ?, ?, 0)",
            ((name, i, HEAVY_PH, HEAVY_PARENT, uint64(1000).stream_to_bytes()) for i, name in enumerate(names)),
        )
        conn.execute(
            "INSERT INTO coin_record VALUES(?, 1, -1, 0, ?, ?, ?, 0)",
            (_h("light-coin"), _h("light-ph"), _h("light-parent"), uint64(1000).stream_to_bytes()),
        )
        conn.commit()
    return names


@contextlib.contextmanager
def _sync_connection(path: Path) -> Generator[sqlite3.Connection, None, None]:
    with contextlib.closing(sqlite3.connect(path)) as conn:
        yield conn


def _vm_steps(conn: sqlite3.Connection, sql: str, params: list[bytes32]) -> int:
    """The number of VDBE instructions a query executes"""
    # load the schema first, so its parsing isn't counted
    conn.execute("SELECT count(*) FROM sqlite_master").fetchall()
    steps = 0

    def count() -> int:
        nonlocal steps
        steps += 1
        return 0

    conn.set_progress_handler(count, 1)
    try:
        conn.execute(sql, params).fetchall()
    finally:
        conn.set_progress_handler(None, 1)
    return steps


@contextlib.asynccontextmanager
async def _file_db(tmp_path: Path, warm_readers: int = 4) -> AsyncGenerator[DBWrapper2, None]:
    async with DBWrapper2.managed(
        database=tmp_path / "blockchain.sqlite", db_version=2, reader_count=4, warm_reader_count=warm_readers
    ) as db_wrapper:
        yield db_wrapper


async def _set_warm_reader_delay(db_wrapper: DBWrapper2, seconds_per_step: float) -> None:
    """Make every warm query step sleep on its sqlite thread, like reads from a cold disk"""

    def delay() -> int:
        time.sleep(seconds_per_step)
        return 0

    connections = [await db_wrapper._warm_connections.get() for _ in range(db_wrapper.warm_reader_count)]
    for conn in connections:
        # a no-op handler every 2**30 steps when there's no delay
        await conn.set_progress_handler(delay, 1 if seconds_per_step > 0 else 2**30)
        db_wrapper._warm_connections.put_nowait(conn)


@pytest.fixture(scope="module")
def tx_block(bt: BlockTools) -> FullBlock:
    block = bt.get_consecutive_blocks(3, guarantee_transaction_block=True)[-1]
    assert block.transactions_info is not None
    return block


def _with_generator(block: FullBlock, generator_seed: str) -> FullBlock:
    """The block, as if it had a different generator"""
    assert block.transactions_info is not None
    return block.replace(
        transactions_info=block.transactions_info.replace(generator_root=_h(f"generator-{generator_seed}"))
    )


def _unfinished(block: FullBlock, bt: BlockTools) -> UnfinishedBlock:
    return make_unfinished_block(block, bt.constants)


def test_warm_keys_from_conds() -> None:
    parent = _h("parent")
    other_parent = _h("other-parent")
    ph = _h("ph")
    conds = _make_conds(
        [
            (parent, ph, 10, [(ph, 10), (_h("dust"), 1), (_h("dust"), 2)]),
            (other_parent, ph, 5, []),
        ]
    )
    keys = CoinWarmKeys.from_conds(conds)
    additions = sorted(
        Coin(parent, puzzle_hash, uint64(amount)).name()
        for puzzle_hash, amount in [(ph, 10), (_h("dust"), 1), (_h("dust"), 2)]
    )
    assert keys.addition_ids == additions
    assert keys.addition_puzzle_hashes == sorted([ph, _h("dust")])
    # only the (ph, 10) output keeps its parent's puzzle hash and amount
    assert keys.ff_puzzle_hashes == [ph]
    assert keys.parent_ids == [parent]
    assert keys.removal_ids == sorted([parent, other_parent])


@pytest.mark.parametrize("legacy", [False, True])
def test_probe_query_plans(tmp_path: Path, legacy: bool) -> None:
    path = tmp_path / "db.sqlite"
    _create_heavy_db(path, legacy=legacy)
    layout = CoinIndexLayout(ff_unspent=True, coin_parent=legacy, full_spent=legacy)
    keys = CoinWarmKeys(
        addition_ids=[_h("a", 0), _h("a", 1)],
        addition_puzzle_hashes=[HEAVY_PH, _h("p")],
        ff_puzzle_hashes=[HEAVY_PH],
        parent_ids=[HEAVY_PARENT],
        removal_ids=[_h("heavy-coin", 7)],
    )
    expected = {
        "SEARCH coin_record USING COVERING INDEX sqlite_autoindex_coin_record_1 (coin_name=?)",
        "SEARCH coin_record USING COVERING INDEX coin_puzzle_hash (puzzle_hash=?)",
        "SEARCH coin_record USING COVERING INDEX coin_record_ph_ff_unspent_idx (puzzle_hash=? AND spent_index=?)",
        "SEARCH c USING INDEX sqlite_autoindex_coin_record_1 (coin_name=?)",
        "SEARCH f USING COVERING INDEX coin_record_ph_ff_unspent_idx (puzzle_hash=? AND spent_index=? AND rowid=?)",
    }
    if legacy:
        expected |= {
            "SEARCH coin_record USING COVERING INDEX coin_parent_index (coin_parent=?)",
            "SEARCH s USING COVERING INDEX coin_spent_index (spent_index=? AND rowid=?)",
        }
    searches: set[str] = set()
    with _sync_connection(path) as conn:
        for sql, params in warm_probes(layout, keys):
            plan = [row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params)]
            for line in plan:
                # the only scans are over the constant key lists
                assert not line.startswith("SCAN") or line in {"SCAN k", "SCAN CONSTANT ROW"} or "CONSTANT ROWS" in line
                if line.startswith("SEARCH"):
                    searches.add(line)
            opcodes = [row[1] for row in conn.execute(f"EXPLAIN {sql}", params)]
            if "ORDER BY rowid DESC LIMIT 1" in sql:
                # one SeekLE to the last entry of the key, then LIMIT 1
                assert "SeekLE" in opcodes
                assert "DecrJumpZero" in opcodes
            else:
                assert "SeekGE" in opcodes
    assert searches == expected


@pytest.mark.parametrize("legacy", [False, True])
def test_probes_do_constant_work_per_key(tmp_path: Path, legacy: bool) -> None:
    """
    Each probe must cost the same for a key with HEAVY_ROWS rows as for a key
    with one row: a seek, never a scan of the key's history.
    """
    path = tmp_path / "db.sqlite"
    heavy_names = _create_heavy_db(path, legacy=legacy)
    layout = CoinIndexLayout(ff_unspent=True, coin_parent=legacy, full_spent=legacy)
    light = CoinWarmKeys([_h("new-coin")], [_h("light-ph")], [_h("light-ph")], [_h("light-parent")], [_h("light-coin")])
    heavy = CoinWarmKeys([_h("new-coin")], [HEAVY_PH], [HEAVY_PH], [HEAVY_PARENT], [heavy_names[HEAVY_ROWS // 2]])
    light_probes = warm_probes(layout, light)
    heavy_probes = warm_probes(layout, heavy)
    assert len(light_probes) == len(heavy_probes) == (5 if legacy else 4)
    with _sync_connection(path) as conn:
        for (sql, light_params), (heavy_sql, heavy_params) in zip(light_probes, heavy_probes):
            assert sql == heavy_sql
            light_steps = _vm_steps(conn, sql, light_params)
            heavy_steps = _vm_steps(conn, sql, heavy_params)
            # a seek or two either way. Scanning the heavy key would take
            # more than HEAVY_ROWS steps (see the control below)
            assert light_steps < 100, sql
            assert heavy_steps < 100, sql
        # control: the step count does expose a scan of the heavy history
        naive = "SELECT count(*) FROM coin_record INDEXED BY coin_puzzle_hash WHERE puzzle_hash IN (?)"
        assert _vm_steps(conn, naive, [HEAVY_PH]) > HEAVY_ROWS


@pytest.mark.anyio
async def test_layout_of_new_and_legacy_databases(tmp_path: Path) -> None:
    async with _file_db(tmp_path) as db_wrapper:
        await CoinStore.create(db_wrapper)
        layout = await CoinIndexLayout.read(db_wrapper)
        assert layout == CoinIndexLayout(ff_unspent=True, coin_parent=False, full_spent=False)

    legacy_path = tmp_path / "legacy"
    legacy_path.mkdir()
    with _sync_connection(legacy_path / "blockchain.sqlite") as conn:
        conn.executescript(LEGACY_SCHEMA)
    async with _file_db(legacy_path) as db_wrapper:
        layout = await CoinIndexLayout.read(db_wrapper)
        assert layout == CoinIndexLayout(ff_unspent=False, coin_parent=True, full_spent=True)

    empty_path = tmp_path / "empty"
    empty_path.mkdir()
    async with _file_db(empty_path) as db_wrapper:
        assert await CoinIndexLayout.read(db_wrapper) is None
        warmer = await CoinStoreWarmer.create(db_wrapper)
        assert not warmer.enabled


@pytest.mark.anyio
@pytest.mark.parametrize("legacy", [False, True])
async def test_warm_block_runs_every_probe(tmp_path: Path, legacy: bool, tx_block: FullBlock) -> None:
    _create_heavy_db(tmp_path / "blockchain.sqlite", legacy=legacy)
    async with _file_db(tmp_path) as db_wrapper:
        async with CoinStoreWarmer.managed(db_wrapper, deadline=30) as warmer:
            warmer.chunk_size = 8
            assert warmer.layout == CoinIndexLayout(ff_unspent=True, coin_parent=legacy, full_spent=legacy)
            conds = _dust_conds("block", spends=6, outputs=40)
            keys = CoinWarmKeys.from_conds(conds)
            warm = warmer.warm_block(tx_block, conds)
            assert isinstance(warm, _BlockWarm)
            await warm.wait()
            job = warm._job
            assert job.complete
            assert job.chunks_total == len(warm_probes(warmer.layout, keys, 8)) > 10
            assert job.names == len(keys.addition_ids) + len(keys.removal_ids)
            assert job.puzzle_hashes == len(keys.addition_puzzle_hashes)


@pytest.mark.anyio
async def test_warm_never_uses_db_readers(tmp_path: Path, tx_block: FullBlock, monkeypatch: pytest.MonkeyPatch) -> None:
    _create_heavy_db(tmp_path / "blockchain.sqlite", legacy=False)
    async with _file_db(tmp_path) as db_wrapper:
        async with CoinStoreWarmer.managed(db_wrapper, deadline=30) as warmer:
            warmer.chunk_size = 4
            # hold every regular reader for the whole warm
            release = asyncio.Event()
            all_held = asyncio.Event()
            held = 0

            async def hold_reader() -> None:
                nonlocal held
                async with db_wrapper.reader_no_transaction():
                    held += 1
                    if held == db_wrapper._num_read_connections:
                        all_held.set()
                    await release.wait()

            holders = [create_referenced_task(hold_reader()) for _ in range(db_wrapper._num_read_connections)]
            await asyncio.wait_for(all_held.wait(), timeout=10)
            assert db_wrapper._read_connections.empty()

            def no_readers() -> None:
                raise AssertionError("warming must not use the reader pool")

            monkeypatch.setattr(db_wrapper, "reader", no_readers)
            monkeypatch.setattr(db_wrapper, "reader_no_transaction", no_readers)

            warm = warmer.warm_block(tx_block, _dust_conds("isolated"))
            assert warm is not None
            await warm.wait()
            assert isinstance(warm, _BlockWarm)
            assert warm._job.complete
            assert warm._job.chunks_done > 1

            monkeypatch.undo()
            release.set()
            await asyncio.gather(*holders)


@pytest.mark.anyio
async def test_deadline_stops_dispatch_without_cancelling_queries(
    tmp_path: Path, tx_block: FullBlock, caplog: pytest.LogCaptureFixture
) -> None:
    _create_heavy_db(tmp_path / "blockchain.sqlite", legacy=False)
    async with _file_db(tmp_path, warm_readers=2) as db_wrapper:
        async with CoinStoreWarmer.managed(db_wrapper, deadline=0.2) as warmer:
            warmer.chunk_size = 1
            await _set_warm_reader_delay(db_wrapper, 0.001)
            start = time.monotonic()
            warm = warmer.warm_block(tx_block, _dust_conds("slow", spends=4, outputs=50))
            assert isinstance(warm, _BlockWarm)
            job = warm._job
            with caplog.at_level(logging.DEBUG, logger="chia.full_node.coin_store_warmer"):
                await warm.wait()
            waited = time.monotonic() - start
            assert waited < 1.0
            assert "deadline_hit=True" in caplog.text
            # the last dispatched chunks are still running on the sqlite threads
            assert job.task is not None and not job.task.done()
            assert job.stopped
            done_at_deadline = job.chunks_done

            # they finish on their own, and nothing more is dispatched
            await asyncio.wait([job.task])
            assert not job.task.cancelled()
            assert not job.failed
            assert done_at_deadline <= job.chunks_done <= done_at_deadline + db_wrapper.warm_reader_count
            assert 0 < job.chunks_done < job.chunks_total
            assert not job.complete

            # a stopped warm isn't reused, and the connections still work
            await _set_warm_reader_delay(db_wrapper, 0)
            assert db_wrapper._warm_connections.qsize() == db_wrapper.warm_reader_count
            again = warmer.warm_block(tx_block, _dust_conds("slow", spends=4, outputs=50))
            assert isinstance(again, _BlockWarm)
            assert again._job is not job
            warmer.deadline = 30
            again._deadline = time.monotonic() + 30
            await again.wait()
            assert again._job.complete


@pytest.mark.anyio
async def test_disabled_without_warm_readers(tmp_path: Path, tx_block: FullBlock, bt: BlockTools) -> None:
    conds = _dust_conds("disabled")
    async with contextlib.AsyncExitStack() as stack:
        in_memory = await stack.enter_async_context(
            DBWrapper2.managed(database=generate_in_memory_db_uri(), uri=True, db_version=2, warm_reader_count=12)
        )
        zero = await stack.enter_async_context(_file_db(tmp_path, warm_readers=0))
        for db_wrapper in (in_memory, zero):
            assert db_wrapper.warm_reader_count == 0
            await CoinStore.create(db_wrapper)
            async with CoinStoreWarmer.managed(db_wrapper) as warmer:
                assert not warmer.enabled
                assert warmer.warm_block(tx_block, conds) is None
                warmer.prewarm_unfinished_block(_unfinished(tx_block, bt), conds)
                assert len(warmer._in_flight) == 0


@pytest.mark.anyio
async def test_nothing_to_warm(tmp_path: Path, tx_block: FullBlock, bt: BlockTools) -> None:
    _create_heavy_db(tmp_path / "blockchain.sqlite", legacy=False)
    async with _file_db(tmp_path) as db_wrapper:
        async with CoinStoreWarmer.managed(db_wrapper) as warmer:
            empty = _make_conds([])
            assert warmer.warm_block(tx_block, empty) is None
            warmer.prewarm_unfinished_block(_unfinished(tx_block, bt), empty)
            assert len(warmer._in_flight) == 0


@pytest.mark.anyio
async def test_unfinished_block_warm_is_reused(
    tmp_path: Path, tx_block: FullBlock, bt: BlockTools, caplog: pytest.LogCaptureFixture
) -> None:
    _create_heavy_db(tmp_path / "blockchain.sqlite", legacy=False)
    async with _file_db(tmp_path) as db_wrapper:
        async with CoinStoreWarmer.managed(db_wrapper, deadline=30) as warmer:
            started: list[_WarmJob] = []
            real_start = warmer._start

            def spy_start(*args: object, **kwargs: object) -> _WarmJob:
                job = real_start(*args, **kwargs)  # type: ignore[arg-type]
                started.append(job)
                return job

            warmer._start = spy_start  # type: ignore[method-assign]
            conds = _dust_conds("reused")
            unfinished = _unfinished(tx_block, bt)

            warmer.prewarm_unfinished_block(unfinished, conds)
            assert len(started) == 1
            # duplicate gossip, including a different foliage for the same generator
            warmer.prewarm_unfinished_block(unfinished, conds)
            warmer.prewarm_unfinished_block(unfinished.replace(foliage_transaction_block=None), conds)
            assert len(started) == 1

            # the full block arrives while the warm is in flight: it waits for that warm
            in_flight = warmer.warm_block(tx_block, conds)
            assert isinstance(in_flight, _BlockWarm)
            assert in_flight._warm_hit
            assert in_flight._job is started[0]
            with caplog.at_level(logging.DEBUG, logger="chia.full_node.coin_store_warmer"):
                await in_flight.wait()
            assert started[0].complete
            assert "warm_hit=True" in caplog.text
            # stopping a reused warm leaves it reusable
            in_flight.stop()
            assert not started[0].stopped

            # and after it finished
            done = warmer.warm_block(tx_block, conds)
            assert isinstance(done, _BlockWarm)
            assert done._warm_hit
            await done.wait()
            assert len(started) == 1

            # a different generator is warmed separately
            other = warmer.warm_block(_with_generator(tx_block, "other"), conds)
            assert isinstance(other, _BlockWarm)
            assert not other._warm_hit
            await other.wait()
            assert len(started) == 2


@pytest.mark.anyio
async def test_background_warms_are_bounded(tmp_path: Path, tx_block: FullBlock, bt: BlockTools) -> None:
    _create_heavy_db(tmp_path / "blockchain.sqlite", legacy=False)
    async with _file_db(tmp_path, warm_readers=2) as db_wrapper:
        await _set_warm_reader_delay(db_wrapper, 0.001)
        async with CoinStoreWarmer.managed(db_wrapper) as warmer:
            warmer.chunk_size = 1
            for i in range(warmer.max_background + 3):
                warmer.prewarm_unfinished_block(
                    _unfinished(_with_generator(tx_block, f"bg{i}"), bt), _dust_conds(f"{i}")
                )
            assert len(warmer._in_flight) == warmer.max_background
            # a full block is never skipped
            warm = warmer.warm_block(_with_generator(tx_block, "full"), _dust_conds("full"))
            assert warm is not None
            assert len(warmer._in_flight) == warmer.max_background + 1
            warm.stop()


@pytest.mark.anyio
async def test_recent_warms_expire(tmp_path: Path, tx_block: FullBlock, bt: BlockTools) -> None:
    _create_heavy_db(tmp_path / "blockchain.sqlite", legacy=False)
    async with _file_db(tmp_path) as db_wrapper:
        async with CoinStoreWarmer.managed(db_wrapper) as warmer:
            warmer.max_recent = 3
            conds = _dust_conds("expire", spends=1, outputs=2)
            for i in range(5):
                warm = warmer.warm_block(_with_generator(tx_block, f"r{i}"), conds)
                assert warm is not None
                await warm.wait()
            assert len(warmer._recent) == 3

            # past the TTL a warm isn't reused
            for job in warmer._recent.values():
                job.started -= warmer.recent_ttl + 1
            warm = warmer.warm_block(_with_generator(tx_block, "r4"), conds)
            assert isinstance(warm, _BlockWarm)
            assert not warm._warm_hit
            assert len(warmer._recent) == 1
            await warm.wait()


@pytest.mark.anyio
async def test_failed_warm_does_not_raise(
    tmp_path: Path, tx_block: FullBlock, caplog: pytest.LogCaptureFixture
) -> None:
    _create_heavy_db(tmp_path / "blockchain.sqlite", legacy=False)
    async with _file_db(tmp_path) as db_wrapper:
        async with CoinStoreWarmer.managed(db_wrapper, deadline=30) as warmer:
            # this database has no coin_parent_index, so its probe fails
            assert warmer.layout is not None
            warmer.layout = CoinIndexLayout(ff_unspent=True, coin_parent=True, full_spent=False)
            with caplog.at_level(logging.WARNING, logger="chia.full_node.coin_store_warmer"):
                warm = warmer.warm_block(tx_block, _dust_conds("failing"))
                assert isinstance(warm, _BlockWarm)
                await warm.wait()
            assert warm._job.failed
            assert not warm._job.complete
            assert "coin store warm query failed" in caplog.text
            # a failed warm isn't reused
            again = warmer.warm_block(tx_block, _dust_conds("failing"))
            assert isinstance(again, _BlockWarm)
            assert not again._warm_hit
            await again.wait()
            assert db_wrapper._warm_connections.qsize() == db_wrapper.warm_reader_count


@pytest.mark.anyio
async def test_close_drains_warms(tmp_path: Path, tx_block: FullBlock, bt: BlockTools) -> None:
    _create_heavy_db(tmp_path / "blockchain.sqlite", legacy=False)
    db_wrapper = await DBWrapper2.create(
        database=tmp_path / "blockchain.sqlite", db_version=2, reader_count=1, warm_reader_count=3
    )
    warm_connections = [db_wrapper._warm_connections.get_nowait() for _ in range(3)]
    for conn in warm_connections:
        db_wrapper._warm_connections.put_nowait(conn)
    try:
        await _set_warm_reader_delay(db_wrapper, 0.001)
        warmer = await CoinStoreWarmer.create(db_wrapper)
        warmer.chunk_size = 1
        warmer.prewarm_unfinished_block(_unfinished(tx_block, bt), _dust_conds("closing"))
        (job,) = warmer._in_flight
        await time_out_assert(10, lambda: job.chunks_done > 0)
        await warmer.close()
        assert job.done and job.task is not None and job.task.done() and not job.task.cancelled()
        assert job.chunks_done < job.chunks_total
        assert len(warmer._in_flight) == 0
        assert not warmer.enabled
        assert warmer.warm_block(tx_block, _dust_conds("after")) is None
        assert db_wrapper._warm_connections.qsize() == 3
    finally:
        await db_wrapper.close()
    assert db_wrapper.warm_reader_count == 0
    for conn in warm_connections:
        assert not conn._running
        assert conn._connection is None


@pytest.mark.limit_consensus_modes(reason="save time")
@pytest.mark.anyio
async def test_blockchain_warms_new_blocks(tmp_path: Path, bt: BlockTools, caplog: pytest.LogCaptureFixture) -> None:
    wallet = WalletTool(bt.constants)
    reward_ph = wallet.get_new_puzzlehash()
    blocks = bt.get_consecutive_blocks(
        6, farmer_reward_puzzle_hash=reward_ph, pool_reward_puzzle_hash=reward_ph, guarantee_transaction_block=True
    )
    coin = next(c for c in blocks[-2].get_included_reward_coins() if c.puzzle_hash == reward_ph)
    spend_bundle = wallet.generate_signed_transaction(uint64(1000), wallet.get_new_puzzlehash(), coin)
    blocks = bt.get_consecutive_blocks(1, blocks, guarantee_transaction_block=True, transaction_data=spend_bundle)
    async with _file_db(tmp_path) as db_wrapper:
        block_store = await BlockStore.create(db_wrapper)
        coin_store = await CoinStore.create(db_wrapper, block_store=block_store)
        height_map = await BlockHeightMap.create(tmp_path, db_wrapper)
        async with CoinStoreWarmer.managed(db_wrapper, deadline=30) as warmer:
            chain = await Blockchain.create(
                coin_store, block_store, height_map, bt.constants, InlineExecutor(), coin_store_warmer=warmer
            )
            with caplog.at_level(logging.DEBUG, logger="chia.full_node.coin_store_warmer"):
                for block in blocks:
                    await _validate_and_add_block(chain, block)
            chain.shut_down()
            peak = chain.get_peak()
            assert peak is not None and peak.height == len(blocks) - 1
            # only the block with spends had anything to warm
            warm_lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("coin store warm:")]
            assert len(warm_lines) == 1
            assert f"height={blocks[-1].height} warm_hit=False" in warm_lines[0]
            assert "deadline_hit=False" in warm_lines[0]
            record = await coin_store.get_coin_record(coin.name())
            assert record is not None and record.spent


@pytest.mark.anyio
async def test_block_warm_log_levels(tmp_path: Path, tx_block: FullBlock, caplog: pytest.LogCaptureFixture) -> None:
    _create_heavy_db(tmp_path / "blockchain.sqlite", legacy=False)
    async with _file_db(tmp_path) as db_wrapper:
        async with CoinStoreWarmer.managed(db_wrapper, deadline=30) as warmer:
            with caplog.at_level(logging.DEBUG, logger="chia.full_node.coin_store_warmer"):
                for seed, outputs, level in [("small", 10, logging.DEBUG), ("dust", LOG_INFO_MIN_KEYS, logging.INFO)]:
                    caplog.clear()
                    warm = warmer.warm_block(
                        _with_generator(tx_block, seed), _dust_conds(seed, spends=1, outputs=outputs)
                    )
                    assert warm is not None
                    await warm.wait()
                    (record,) = [r for r in caplog.records if r.getMessage().startswith("coin store warm:")]
                    assert record.levelno == level
                    assert "deadline_hit=False" in record.getMessage()
