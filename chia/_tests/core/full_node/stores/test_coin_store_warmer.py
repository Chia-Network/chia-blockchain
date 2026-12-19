from __future__ import annotations

import ast
import asyncio
import contextlib
import inspect
import logging
import sqlite3
import textwrap
import time
from collections.abc import AsyncGenerator, Generator
from pathlib import Path

import pytest
from chia_rs import SpendBundleConditions, SpendConditions
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint32, uint64

from chia._tests.blockchain.blockchain_test_utils import _validate_and_add_block
from chia._tests.util.time_out_assert import time_out_assert
from chia.consensus.block_height_map import BlockHeightMap
from chia.consensus.blockchain import Blockchain
from chia.consensus.coin_store_protocol import CoinStoreProtocol, NewBlockHintKey
from chia.full_node.block_store import BlockStore
from chia.full_node.coin_store import CoinStore
from chia.full_node.coin_store_warmer import (
    LOG_INFO_MIN_KEYS,
    CoinIndexLayout,
    CoinStoreWarmer,
    CoinWarmKeys,
    _WarmJob,
    warm_probes,
)
from chia.simulator.block_tools import BlockTools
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


@contextlib.asynccontextmanager
async def _warm_store(
    tmp_path: Path, warm_readers: int = 4, *, legacy: bool = False
) -> AsyncGenerator[tuple[CoinStore, CoinStoreWarmer], None]:
    """A CoinStore over a heavy database, and its warmer"""
    _create_heavy_db(tmp_path / "blockchain.sqlite", legacy=legacy)
    async with _file_db(tmp_path, warm_readers) as db_wrapper:
        async with CoinStore.managed(db_wrapper) as coin_store:
            assert coin_store._warmer is not None
            yield coin_store, coin_store._warmer


def _key(seed: str) -> NewBlockHintKey:
    return _h(f"generator-{seed}"), bytes32.zeros


def _job(warmer: CoinStoreWarmer, key: NewBlockHintKey) -> _WarmJob:
    job = warmer._recent[key]
    assert job.task is not None
    return job


async def _finish(job: _WarmJob) -> None:
    assert job.task is not None
    await asyncio.wait([job.task])


def _spend_conds(coin_ids: list[bytes32]) -> SpendBundleConditions:
    """Spends of existing heavy coins, each creating two coins"""
    return _make_conds(
        [(coin_id, HEAVY_PH, 1000, [(HEAVY_PH, 1000), (_h("out", i), 1)]) for i, coin_id in enumerate(coin_ids)]
    )


def _reward_coins() -> list[Coin]:
    return [Coin(_h("reward-parent", i), _h("reward-ph"), uint64(1)) for i in range(2)]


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
        async with CoinStore.managed(db_wrapper) as coin_store:
            assert coin_store._warmer is not None
            assert coin_store._warmer.layout == CoinIndexLayout(ff_unspent=True, coin_parent=False, full_spent=False)
            assert coin_store._unspent_lineage_for_ph_idx == "coin_record_ph_ff_unspent_idx"
            assert not coin_store._has_coin_parent_index

    legacy_path = tmp_path / "legacy"
    legacy_path.mkdir()
    async with _warm_store(legacy_path, legacy=True) as (_, warmer):
        assert warmer.layout == CoinIndexLayout(ff_unspent=True, coin_parent=True, full_spent=True)

    # a legacy database with coins never gets the ff unspent index
    old_path = tmp_path / "old"
    old_path.mkdir()
    with _sync_connection(old_path / "blockchain.sqlite") as conn:
        conn.executescript(LEGACY_SCHEMA)
        conn.execute("INSERT INTO coin_record VALUES(?, 1, 0, 0, ?, ?, ?, 0)", (_h("c"), _h("p"), _h("q"), b"\0" * 8))
        conn.commit()
    async with _file_db(old_path) as db_wrapper:
        async with CoinStore.managed(db_wrapper) as coin_store:
            assert coin_store._warmer is not None
            assert coin_store._warmer.layout == CoinIndexLayout(ff_unspent=False, coin_parent=True, full_spent=True)
            assert coin_store._unspent_lineage_for_ph_idx == "coin_puzzle_hash"
            assert coin_store._has_coin_parent_index


@pytest.mark.anyio
@pytest.mark.parametrize("legacy", [False, True])
async def test_hint_warms_every_probe(tmp_path: Path, legacy: bool) -> None:
    async with _warm_store(tmp_path, legacy=legacy) as (coin_store, warmer):
        warmer.chunk_size = 8
        conds = _dust_conds("block", spends=6, outputs=40)
        keys = CoinWarmKeys.from_conds(conds)
        coin_store.hint_new_block(conds, _key("block"))
        job = _job(warmer, _key("block"))
        await _finish(job)
        assert job.complete
        assert job.chunks_total == len(warm_probes(warmer.layout, keys, 8)) > 10
        assert job.names == len(keys.addition_ids) + len(keys.removal_ids)
        assert job.puzzle_hashes == len(keys.addition_puzzle_hashes)


@pytest.mark.anyio
async def test_warm_never_uses_db_readers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _warm_store(tmp_path) as (coin_store, warmer):
        db_wrapper = coin_store.db_wrapper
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

        coin_store.hint_new_block(_dust_conds("isolated"), _key("isolated"))
        job = _job(warmer, _key("isolated"))
        await _finish(job)
        assert job.complete
        assert job.chunks_done > 1

        monkeypatch.undo()
        release.set()
        await asyncio.gather(*holders)


@pytest.mark.anyio
async def test_hint_new_block_is_synchronous_and_never_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    assert not inspect.iscoroutinefunction(CoinStoreProtocol.hint_new_block)
    assert not inspect.iscoroutinefunction(CoinStore.hint_new_block)
    async with _warm_store(tmp_path) as (coin_store, warmer):

        def broken_warm(conds: SpendBundleConditions, key: NewBlockHintKey) -> None:
            raise RuntimeError("broken warmer")

        monkeypatch.setattr(warmer, "warm", broken_warm)
        with caplog.at_level(logging.ERROR, logger="chia.full_node.coin_store"):
            assert coin_store.hint_new_block(_dust_conds("broken"), _key("broken")) is None  # type: ignore[func-returns-value]
        assert "coin store warm hint failed" in caplog.text
        assert "broken warmer" in caplog.text
        assert len(warmer._in_flight) == 0


@pytest.mark.anyio
async def test_hint_new_block_is_a_no_op_without_warm_readers(tmp_path: Path) -> None:
    async with contextlib.AsyncExitStack() as stack:
        in_memory = await stack.enter_async_context(
            DBWrapper2.managed(database=generate_in_memory_db_uri(), uri=True, db_version=2, warm_reader_count=12)
        )
        zero = await stack.enter_async_context(_file_db(tmp_path, warm_readers=0))
        for db_wrapper in (in_memory, zero):
            assert db_wrapper.warm_reader_count == 0
            coin_store = await CoinStore.create(db_wrapper)
            assert coin_store._warmer is None
            tasks = asyncio.all_tasks()
            coin_store.hint_new_block(_dust_conds("disabled"), _key("disabled"))
            await coin_store.new_block(uint32(1), uint64(0), _reward_coins(), [], [])
            assert asyncio.all_tasks() == tasks
            await coin_store.close()


@pytest.mark.anyio
async def test_hints_after_close_or_with_closed_db_never_raise(tmp_path: Path) -> None:
    _create_heavy_db(tmp_path / "blockchain.sqlite", legacy=False)
    db_wrapper = await DBWrapper2.create(
        database=tmp_path / "blockchain.sqlite", db_version=2, reader_count=1, warm_reader_count=2
    )
    coin_store = await CoinStore.create(db_wrapper)
    warmer = coin_store._warmer
    assert warmer is not None
    # the wrong shutdown order: the warm readers close first
    await db_wrapper.close()
    coin_store.hint_new_block(_dust_conds("closed-db"), _key("closed-db"))
    job = _job(warmer, _key("closed-db"))
    await _finish(job)
    assert not job.complete
    assert not job.reusable

    await coin_store.close()
    coin_store.hint_new_block(_dust_conds("after-close"), _key("after-close"))
    assert len(warmer._recent) == 0
    assert len(warmer._in_flight) == 0


@pytest.mark.anyio
async def test_nothing_to_warm(tmp_path: Path) -> None:
    async with _warm_store(tmp_path) as (coin_store, warmer):
        coin_store.hint_new_block(_make_conds([]), _key("empty"))
        assert len(warmer._in_flight) == 0
        assert len(warmer._recent) == 0


@pytest.mark.anyio
async def test_repeated_key_reuses_the_warm(tmp_path: Path) -> None:
    async with _warm_store(tmp_path, warm_readers=2) as (coin_store, warmer):
        warmer.chunk_size = 1
        await _set_warm_reader_delay(coin_store.db_wrapper, 0.001)
        conds = _dust_conds("reused")
        # the unfinished block, its duplicate gossip, then the full block while the warm is in flight
        coin_store.hint_new_block(conds, _key("reused"))
        job = _job(warmer, _key("reused"))
        coin_store.hint_new_block(conds, _key("reused"))
        coin_store.hint_new_block(conds, _key("reused"))
        assert warmer._in_flight == [job]
        assert job.reusable

        await _set_warm_reader_delay(coin_store.db_wrapper, 0)
        await _finish(job)
        assert job.complete
        # and after it finished
        coin_store.hint_new_block(conds, _key("reused"))
        assert len(warmer._in_flight) == 0
        assert _job(warmer, _key("reused")) is job

        # a different generator is warmed separately
        coin_store.hint_new_block(conds, _key("other"))
        other = _job(warmer, _key("other"))
        assert other is not job
        await _finish(other)


@pytest.mark.anyio
async def test_new_block_stops_its_warm_and_competing_warms(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    heavy = [_h("heavy-coin", i) for i in range(30)]
    async with _warm_store(tmp_path, warm_readers=2) as (coin_store, warmer):
        warmer.chunk_size = 1
        await _set_warm_reader_delay(coin_store.db_wrapper, 0.001)
        block = _spend_conds(heavy[0:4])
        # a competing block at the same height spends the same first coin
        competing = _spend_conds([heavy[0], *heavy[10:20]])
        unrelated = _spend_conds(heavy[20:30])
        for seed, conds in [("block", block), ("competing", competing), ("unrelated", unrelated)]:
            coin_store.hint_new_block(conds, _key(seed))
        job = _job(warmer, _key("block"))
        competing_job = _job(warmer, _key("competing"))
        unrelated_job = _job(warmer, _key("unrelated"))
        await time_out_assert(10, lambda: job.chunks_done > 0)

        with caplog.at_level(logging.DEBUG, logger="chia.full_node.coin_store_warmer"):
            await coin_store.new_block(uint32(1), uint64(0), _reward_coins(), [], heavy[0:4])
        assert job.stopped and competing_job.stopped
        assert not unrelated_job.stopped
        assert list(warmer._recent) == [_key("unrelated")]
        assert "coin store warm: height=1 complete=False" in caplog.text
        for record in await coin_store.get_coin_records(heavy[0:4]):
            assert record.spent_block_index == 1

        # stopping only stops dispatch: the in-flight chunks finish, uncancelled
        await _finish(job)
        assert job.task is not None and not job.task.cancelled()
        assert not job.failed
        assert 0 < job.chunks_done < job.chunks_total
        # so a later hint for the same block warms again
        coin_store.hint_new_block(block, _key("block"))
        assert _job(warmer, _key("block")) is not job


@pytest.mark.anyio
async def test_new_hints_stop_the_oldest_running_warms(tmp_path: Path) -> None:
    async with _warm_store(tmp_path, warm_readers=2) as (coin_store, warmer):
        warmer.chunk_size = 1
        await _set_warm_reader_delay(coin_store.db_wrapper, 0.001)
        seeds = [f"run{i}" for i in range(warmer.max_running + 2)]
        for seed in seeds:
            coin_store.hint_new_block(_dust_conds(seed), _key(seed))
        jobs = [_job(warmer, _key(seed)) for seed in seeds]
        assert [job.stopped for job in jobs] == [True, True] + [False] * warmer.max_running
        # a stopped warm isn't reused
        coin_store.hint_new_block(_dust_conds(seeds[0]), _key(seeds[0]))
        assert _job(warmer, _key(seeds[0])) is not jobs[0]
        assert sum(1 for job in warmer._in_flight if not job.stopped) == warmer.max_running


@pytest.mark.anyio
async def test_recent_warms_expire(tmp_path: Path) -> None:
    async with _warm_store(tmp_path) as (coin_store, warmer):
        warmer.max_recent = 3
        conds = _dust_conds("expire", spends=1, outputs=2)
        for i in range(5):
            coin_store.hint_new_block(conds, _key(f"r{i}"))
            await _finish(_job(warmer, _key(f"r{i}")))
        assert list(warmer._recent) == [_key(f"r{i}") for i in range(2, 5)]

        # past the TTL a warm isn't reused
        old = _job(warmer, _key("r4"))
        for job in warmer._recent.values():
            job.started -= warmer.recent_ttl + 1
        coin_store.hint_new_block(conds, _key("r4"))
        assert list(warmer._recent) == [_key("r4")]
        assert _job(warmer, _key("r4")) is not old
        await _finish(_job(warmer, _key("r4")))


@pytest.mark.anyio
async def test_failed_warm_is_logged_and_not_reused(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    async with _warm_store(tmp_path) as (coin_store, warmer):
        # this database has no coin_parent_index, so its probe fails
        warmer.layout = CoinIndexLayout(ff_unspent=True, coin_parent=True, full_spent=False)
        with caplog.at_level(logging.WARNING, logger="chia.full_node.coin_store_warmer"):
            coin_store.hint_new_block(_dust_conds("failing"), _key("failing"))
            job = _job(warmer, _key("failing"))
            await _finish(job)
        assert job.failed
        assert not job.reusable
        assert "coin store warm query failed" in caplog.text
        coin_store.hint_new_block(_dust_conds("failing"), _key("failing"))
        again = _job(warmer, _key("failing"))
        assert again is not job
        await _finish(again)
        assert coin_store.db_wrapper._warm_connections.qsize() == coin_store.db_wrapper.warm_reader_count


@pytest.mark.anyio
async def test_managed_drains_warms_before_the_db_wrapper_closes(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _create_heavy_db(tmp_path / "blockchain.sqlite", legacy=False)
    with caplog.at_level(logging.DEBUG):
        async with _file_db(tmp_path, warm_readers=3) as db_wrapper:
            warm_connections = [db_wrapper._warm_connections.get_nowait() for _ in range(3)]
            for conn in warm_connections:
                db_wrapper._warm_connections.put_nowait(conn)
            await _set_warm_reader_delay(db_wrapper, 0.001)
            async with CoinStore.managed(db_wrapper) as coin_store:
                warmer = coin_store._warmer
                assert warmer is not None
                warmer.chunk_size = 1
                coin_store.hint_new_block(_dust_conds("closing"), _key("closing"))
                job = _job(warmer, _key("closing"))
                await time_out_assert(10, lambda: job.chunks_done > 0)
            # every warm finished before the db_wrapper started closing its connections
            assert job.done and job.task is not None and job.task.done() and not job.task.cancelled()
            assert not job.failed
            assert job.chunks_done < job.chunks_total
            assert len(warmer._in_flight) == 0
            assert db_wrapper._warm_connections.qsize() == 3
    assert db_wrapper.warm_reader_count == 0
    for conn in warm_connections:
        assert not conn._running
        assert conn._connection is None
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert not any(task.get_name() == "coin_store_warm" for task in asyncio.all_tasks())


def test_add_block_has_no_await_between_include_spends_and_try() -> None:
    """
    Once add_block() commits a block's spends into fork_info, only the try
    block can roll them back, so nothing in between may be a suspension point
    (where a cancellation would leave fork_info with a block that isn't in the DB)
    """
    source = textwrap.dedent(inspect.getsource(Blockchain.add_block))
    (function,) = ast.parse(source).body
    assert isinstance(function, ast.AsyncFunctionDef)
    body = function.body
    include_spends = [
        i
        for i, statement in enumerate(body)
        if isinstance(statement, ast.Expr) and "fork_info.include_spends(" in ast.unparse(statement)
    ]
    assert len(include_spends) == 1
    try_index = next(i for i in range(include_spends[0], len(body)) if isinstance(body[i], ast.Try))
    between = body[include_spends[0] : try_index]
    suspending = (ast.Await, ast.AsyncWith, ast.AsyncFor)
    assert [ast.unparse(n) for s in between for n in ast.walk(s) if isinstance(n, suspending)] == []
    # and the hint before body validation is a plain call
    hint = [s for s in body if "hint_new_block" in ast.unparse(s)]
    assert len(hint) == 1
    assert not any(isinstance(n, suspending) for n in ast.walk(hint[0]))


@pytest.mark.limit_consensus_modes(reason="save time")
@pytest.mark.anyio
async def test_blockchain_hints_new_blocks(tmp_path: Path, bt: BlockTools, caplog: pytest.LogCaptureFixture) -> None:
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
        async with CoinStore.managed(db_wrapper, block_store=block_store) as coin_store:
            height_map = await BlockHeightMap.create(tmp_path, db_wrapper)
            chain = await Blockchain.create(coin_store, block_store, height_map, bt.constants, InlineExecutor())
            with caplog.at_level(logging.DEBUG, logger="chia.full_node.coin_store_warmer"):
                for block in blocks:
                    await _validate_and_add_block(chain, block)
            chain.shut_down()
            peak = chain.get_peak()
            assert peak is not None and peak.height == len(blocks) - 1
            # only the block with spends had anything to warm, and writing it retired its warm
            warm_lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("coin store warm:")]
            assert len(warm_lines) == 1
            assert f"height={blocks[-1].height} complete=" in warm_lines[0]
            assert coin_store._warmer is not None and len(coin_store._warmer._recent) == 0
            record = await coin_store.get_coin_record(coin.name())
            assert record is not None and record.spent


@pytest.mark.anyio
async def test_block_written_log_levels(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    async with _warm_store(tmp_path) as (coin_store, warmer):
        with caplog.at_level(logging.DEBUG, logger="chia.full_node.coin_store_warmer"):
            for seed, outputs, level in [("small", 10, logging.DEBUG), ("dust", LOG_INFO_MIN_KEYS, logging.INFO)]:
                caplog.clear()
                conds = _dust_conds(seed, spends=1, outputs=outputs)
                coin_store.hint_new_block(conds, _key(seed))
                await _finish(_job(warmer, _key(seed)))
                warmer.block_written(uint32(7), [bytes32(conds.spends[0].coin_id)])
                (record,) = [r for r in caplog.records if r.getMessage().startswith("coin store warm:")]
                assert record.levelno == level
                assert "height=7 complete=True" in record.getMessage()
