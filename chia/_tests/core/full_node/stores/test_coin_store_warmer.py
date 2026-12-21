from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import random
import re
import sqlite3
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from pathlib import Path

import pytest
from chia_rs import G2Element, SpendBundleConditions, SpendConditions, TransactionsInfo
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint32, uint64

from chia._tests.blockchain.blockchain_test_utils import _validate_and_add_block
from chia._tests.util.time_out_assert import time_out_assert
from chia.consensus import blockchain as blockchain_module
from chia.consensus.block_body_validation import ForkInfo
from chia.consensus.block_height_map import BlockHeightMap
from chia.consensus.blockchain import Blockchain
from chia.consensus.coin_store_protocol import CoinStoreProtocol
from chia.full_node import coin_store_warmer, sqlite_stores
from chia.full_node.block_store import BlockStore
from chia.full_node.coin_store import _COIN_NAME_INDEX, _PUZZLE_HASH_INDEX, CoinIndexLayout, CoinStore
from chia.full_node.coin_store_warmer import (
    _SIBLING_LEAF_OFFSET,
    LOG_INFO_MIN_KEYS,
    CoinStoreWarmer,
    CoinWarmKeys,
    _WarmJob,
    warm_probes,
)
from chia.full_node.sqlite_stores import _is_plain_database_file, sqlite_node_stores
from chia.simulator.block_tools import BlockTools
from chia.simulator.wallet_tools import WalletTool
from chia.types.blockchain_format.coin import Coin
from chia.util.db_wrapper import DBWrapper2, generate_in_memory_db_uri
from chia.util.hash import std_hash
from chia.util.inline_executor import InlineExecutor
from chia.util.task_referencer import create_referenced_task

HEAVY_ROWS = 50_000

HintKey = tuple[bytes32, bytes32]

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
async def _file_db(tmp_path: Path) -> AsyncGenerator[DBWrapper2, None]:
    async with DBWrapper2.managed(database=tmp_path / "blockchain.sqlite", db_version=2, reader_count=4) as db_wrapper:
        yield db_wrapper


def _layout(legacy: bool = False) -> CoinIndexLayout:
    return CoinIndexLayout(ff_unspent=True, coin_parent=legacy, full_spent=legacy)


@contextlib.asynccontextmanager
async def _warm_store(
    tmp_path: Path, warm_readers: int = 4, *, legacy: bool = False
) -> AsyncGenerator[tuple[CoinStore, CoinStoreWarmer], None]:
    """A CoinStore over a heavy database, and its warmer"""
    db_path = tmp_path / "blockchain.sqlite"
    _create_heavy_db(db_path, legacy=legacy)
    async with _file_db(tmp_path) as db_wrapper:
        async with CoinStoreWarmer.managed(db_path, warm_readers, _layout(legacy)) as warmer:
            async with CoinStore.managed(db_wrapper, warmer=warmer) as coin_store:
                yield coin_store, warmer


def _key(seed: str) -> HintKey:
    return _h(f"generator-{seed}"), bytes32.zeros


def _transactions_info(key: HintKey) -> TransactionsInfo:
    return TransactionsInfo(key[0], key[1], G2Element(), uint64(0), uint64(0), [])


def _hint(coin_store: CoinStore, conds: SpendBundleConditions | None, seed: str) -> None:
    coin_store.hint_new_block(conds, _transactions_info(_key(seed)))


def _job(warmer: CoinStoreWarmer, key: HintKey) -> _WarmJob:
    return warmer._recent[key]


async def _wait_done(job: _WarmJob) -> None:
    await time_out_assert(10, lambda: job.done)


def _spend_conds(coin_ids: list[bytes32]) -> SpendBundleConditions:
    """Spends of existing heavy coins, each creating two coins"""
    return _make_conds(
        [(coin_id, HEAVY_PH, 1000, [(HEAVY_PH, 1000), (_h("out", i), 1)]) for i, coin_id in enumerate(coin_ids)]
    )


def _reward_coins(seed: str = "") -> list[Coin]:
    return [Coin(_h(f"reward-parent-{seed}", i), _h("reward-ph"), uint64(1)) for i in range(2)]


async def _set_warm_delay(warmer: CoinStoreWarmer, seconds_per_step: float) -> None:
    """Make every warm query step sleep on its sqlite thread, like reads from a cold disk"""

    def delay() -> int:
        time.sleep(seconds_per_step)
        return 0

    for connection in warmer._connections:
        # a no-op handler every 2**30 steps when there's no delay
        await connection.set_progress_handler(delay, 1 if seconds_per_step > 0 else 2**30)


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
        "SEARCH coin_record USING COVERING INDEX sqlite_autoindex_coin_record_1 (coin_name<?)",
        "SEARCH coin_record USING COVERING INDEX sqlite_autoindex_coin_record_1 (coin_name>?)",
        "SEARCH coin_record USING COVERING INDEX coin_puzzle_hash (puzzle_hash=?)",
        "SEARCH coin_record USING COVERING INDEX coin_puzzle_hash (puzzle_hash<?)",
        "SEARCH coin_record USING COVERING INDEX coin_puzzle_hash (puzzle_hash>?)",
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
        probes, _ = warm_probes(layout, keys)
        for sql, params in probes:
            plan = [row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params)]
            for line in plan:
                # the only scans are over the constant key lists
                assert not line.startswith("SCAN") or line in {"SCAN k", "SCAN CONSTANT ROW"} or "CONSTANT ROWS" in line
                assert "TEMP B-TREE" not in line
                if line.startswith("SEARCH"):
                    searches.add(line)
            opcodes = [row[1] for row in conn.execute(f"EXPLAIN {sql}", params)]
            if f"OFFSET {_SIBLING_LEAF_OFFSET}" in sql:
                assert "SeekLE" in opcodes
                assert "SeekGT" in opcodes
                assert "Prev" in opcodes
                assert "Next" in opcodes
            elif "ORDER BY rowid DESC LIMIT 1" in sql:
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
    light_probes, _ = warm_probes(layout, light)
    heavy_probes, _ = warm_probes(layout, heavy)
    assert len(light_probes) == len(heavy_probes) == (7 if legacy else 6)
    with _sync_connection(path) as conn:
        for (sql, light_params), (heavy_sql, heavy_params) in zip(light_probes, heavy_probes):
            assert sql == heavy_sql
            light_steps = _vm_steps(conn, sql, light_params)
            heavy_steps = _vm_steps(conn, sql, heavy_params)
            # a seek or two either way. Scanning the heavy key would take
            # more than HEAVY_ROWS steps (see the control below)
            if f"OFFSET {_SIBLING_LEAF_OFFSET}" in sql:
                assert light_steps < 1000, sql
                assert heavy_steps < 1000, sql
                assert abs(heavy_steps - light_steps) < 100, sql
            else:
                assert light_steps < 100, sql
                assert heavy_steps < 100, sql
        # control: the step count does expose a scan of the heavy history
        naive = "SELECT count(*) FROM coin_record INDEXED BY coin_puzzle_hash WHERE puzzle_hash IN (?)"
        assert _vm_steps(conn, naive, [HEAVY_PH]) > HEAVY_ROWS


def _create_probe_db(path: Path, count: int) -> list[bytes32]:
    keys = [bytes32(i.to_bytes(32, "big")) for i in range(1, count + 1)]
    with _sync_connection(path) as conn:
        conn.executescript(LEGACY_SCHEMA)
        conn.executemany(
            "INSERT INTO coin_record VALUES(?, 0, -1, 0, ?, ?, ?, 0)",
            ((key, key, key, uint64(1000).stream_to_bytes()) for key in keys),
        )
        conn.commit()
    return keys


def _sibling_probe_results(conn: sqlite3.Connection, key: bytes32) -> list[list[tuple[int, int]]]:
    layout = CoinIndexLayout(ff_unspent=False, coin_parent=False, full_spent=False)
    keys = CoinWarmKeys(
        addition_ids=[key],
        addition_puzzle_hashes=[key],
        ff_puzzle_hashes=[],
        parent_ids=[],
        removal_ids=[],
    )
    probes, _ = warm_probes(layout, keys)
    sibling = [probe for probe in probes if "OFFSET" in probe[0]]
    assert len(sibling) == 2
    return [conn.execute(sql, params).fetchall() for sql, params in sibling]


def test_sibling_leaf_probe_edges(tmp_path: Path) -> None:
    path = tmp_path / "sibling.sqlite"
    keys = _create_probe_db(path, 600)
    with _sync_connection(path) as conn:
        middle = keys[len(keys) // 2]
        assert _sibling_probe_results(conn, middle) == [[(1, 1)], [(1, 1)]]
        assert _sibling_probe_results(conn, bytes32.zeros) == [[(0, 1)], [(0, 1)]]
        assert _sibling_probe_results(conn, bytes32(b"\xff" * 32)) == [[(1, 0)], [(1, 0)]]

    empty_path = tmp_path / "empty.sqlite"
    _create_probe_db(empty_path, 0)
    with _sync_connection(empty_path) as conn:
        assert _sibling_probe_results(conn, bytes32.zeros) == [[(0, 0)], [(0, 0)]]

    small_path = tmp_path / "small.sqlite"
    _create_probe_db(small_path, _SIBLING_LEAF_OFFSET - 1)
    with _sync_connection(small_path) as conn:
        assert _sibling_probe_results(conn, bytes32.zeros) == [[(0, 0)], [(0, 0)]]


SIBLING_ROWS = 30_000
SIBLING_FIRST_ROWID = 300_000_000


def _create_sibling_db(path: Path) -> None:
    """Random 32-byte keys with 4-byte rowids, vacuumed so leaves are near full"""
    rng = random.Random(0)
    with _sync_connection(path) as conn:
        conn.executescript(LEGACY_SCHEMA)
        conn.executemany(
            "INSERT INTO coin_record(rowid, coin_name, confirmed_index, spent_index, coinbase, "
            "puzzle_hash, coin_parent, amount, timestamp) VALUES (?, ?, 0, -1, 0, ?, ?, ?, 0)",
            (
                (
                    SIBLING_FIRST_ROWID + index,
                    rng.randbytes(32),
                    rng.randbytes(32),
                    rng.randbytes(32),
                    uint64(1000).stream_to_bytes(),
                )
                for index in range(SIBLING_ROWS)
            ),
        )
        conn.commit()
        # rewrite the file so the main database holds every page and the
        # indexes are packed
        conn.execute("VACUUM")
        conn.commit()


def _page_size(path: Path) -> int:
    with open(path, "rb") as file:
        header = file.read(100)
    size = int.from_bytes(header[16:18], "big")
    return 65536 if size == 1 else size


def _varint(data: bytes, offset: int) -> tuple[int, int]:
    value = 0
    for index in range(9):
        byte = data[offset + index]
        if index == 8:
            return (value << 8) | byte, offset + 9
        value = (value << 7) | (byte & 0x7F)
        if not byte & 0x80:
            return value, offset + index + 1
    raise AssertionError("unterminated varint")


def _serial_type_size(serial_type: int) -> int:
    if serial_type in {0, 8, 9}:
        return 0
    if 1 <= serial_type <= 6:
        return (1, 2, 3, 4, 6, 8)[serial_type - 1]
    assert serial_type >= 12
    return (serial_type - 12) // 2 if serial_type % 2 == 0 else (serial_type - 13) // 2


def _decode_serial(serial_type: int, raw: bytes) -> bytes | int:
    if serial_type == 0:
        return b""
    if serial_type == 8:
        return 0
    if serial_type == 9:
        return 1
    if 1 <= serial_type <= 6:
        return int.from_bytes(raw, "big", signed=True)
    return raw


def _parse_index_leaf_cell(page: bytes, cell_offset: int) -> tuple[bytes, int]:
    payload_length, offset = _varint(page, cell_offset)
    payload = page[offset : offset + payload_length]
    header_length, offset = _varint(payload, 0)
    serial_types = []
    while offset < header_length:
        serial_type, offset = _varint(payload, offset)
        serial_types.append(serial_type)
    body = header_length
    values: list[bytes | int] = []
    for serial_type in serial_types:
        size = _serial_type_size(serial_type)
        values.append(_decode_serial(serial_type, payload[body : body + size]))
        body += size
    key = values[0]
    rowid = values[-1]
    assert isinstance(key, bytes)
    assert isinstance(rowid, int)
    return key, rowid


def _read_page(path: Path, page_size: int, page_number: int) -> bytes:
    with open(path, "rb") as file:
        file.seek((page_number - 1) * page_size)
        return file.read(page_size)


def _index_leaves(path: Path, page_size: int, root: int) -> list[list[tuple[bytes, int]]]:
    """Walk an index B-tree in key order and return each leaf's (key, rowid) cells"""
    leaves: list[list[tuple[bytes, int]]] = []

    def walk(page_number: int) -> None:
        page = _read_page(path, page_size, page_number)
        # page 1 carries the 100-byte database header before the B-tree header
        header = 100 if page_number == 1 else 0
        page_type = page[header]
        cell_count = int.from_bytes(page[header + 3 : header + 5], "big")
        if page_type == 0x0A:  # leaf index page
            array = header + 8
            cells = []
            for cell in range(cell_count):
                pointer = int.from_bytes(page[array + 2 * cell : array + 2 * cell + 2], "big")
                cells.append(_parse_index_leaf_cell(page, pointer))
            leaves.append(cells)
        elif page_type == 0x02:  # interior index page
            array = header + 12
            children = []
            for cell in range(cell_count):
                pointer = int.from_bytes(page[array + 2 * cell : array + 2 * cell + 2], "big")
                children.append(int.from_bytes(page[pointer : pointer + 4], "big"))
            children.append(int.from_bytes(page[header + 8 : header + 12], "big"))
            for child in children:
                walk(child)
        else:
            raise AssertionError(f"unexpected B-tree page type {page_type:#x}")

    walk(root)
    return leaves


@pytest.mark.parametrize(("index", "column"), [(_COIN_NAME_INDEX, "coin_name"), (_PUZZLE_HASH_INDEX, "puzzle_hash")])
def test_sibling_leaf_probes_cross_leaf_boundaries(tmp_path: Path, index: str, column: str) -> None:
    path = tmp_path / "sibling.sqlite"
    _create_sibling_db(path)

    layout = CoinIndexLayout(ff_unspent=False, coin_parent=False, full_spent=False)
    keys = CoinWarmKeys([bytes32.zeros], [bytes32.zeros], [], [], [])
    probes, _ = warm_probes(layout, keys)
    (sibling_sql,) = [sql for sql, _ in probes if "OFFSET" in sql and column in sql]
    offsets = {int(value) for value in re.findall(r"OFFSET (\d+)", sibling_sql)}
    assert len(offsets) == 1
    offset = offsets.pop()

    with _sync_connection(path) as conn:
        root_row = conn.execute(
            "SELECT rootpage FROM sqlite_master WHERE type = 'index' AND name = ?", (index,)
        ).fetchone()
        assert root_row is not None
        leaves = _index_leaves(path, _page_size(path), root_row[0])
        assert len(leaves) > 2
        # probe keys identify exact cells only when the indexed keys are unique
        index_keys = [key for leaf in leaves for key, _ in leaf]
        assert len(index_keys) == len(set(index_keys))
        max_cells = max(len(leaf) for leaf in leaves)
        # the production offset must be able to skip a full leaf
        assert _SIBLING_LEAF_OFFSET >= max_cells
        full_leaves = [
            leaf_index
            for leaf_index, leaf in enumerate(leaves)
            if 0 < leaf_index < len(leaves) - 1 and len(leaf) == max_cells
        ]
        assert full_leaves
        # pick a full leaf near the middle so there are entries on both sides
        target_index = min(full_leaves, key=lambda leaf_index: abs(leaf_index - len(leaves) // 2))
        target = leaves[target_index]
        rowid_to_leaf = {rowid: leaf_index for leaf_index, leaf in enumerate(leaves) for _, rowid in leaf}
        backward_sql = (
            f"SELECT rowid FROM coin_record INDEXED BY {index} "
            f"WHERE {column} <= ? ORDER BY {column} DESC, rowid DESC LIMIT 1 OFFSET {offset}"
        )
        forward_sql = (
            f"SELECT rowid FROM coin_record INDEXED BY {index} "
            f"WHERE {column} > ? ORDER BY {column} ASC, rowid ASC LIMIT 1 OFFSET {offset}"
        )

        def scan(sql: str, key: bytes) -> int:
            row = conn.execute(sql, (key,)).fetchone()
            assert row is not None and row[0] is not None
            return int(row[0])

        # stepping back from the first cell crosses into an earlier leaf
        assert rowid_to_leaf[scan(backward_sql, target[0][0])] < target_index
        # stepping forward from the last cell crosses into a later leaf
        assert rowid_to_leaf[scan(forward_sql, target[-1][0])] > target_index
        # from either end, the scans reach both adjacent leaves, so the offset
        # must be large enough to skip a full leaf in either direction
        assert rowid_to_leaf[scan(forward_sql, target[0][0])] > target_index
        assert rowid_to_leaf[scan(backward_sql, target[-1][0])] < target_index


def test_sibling_warming_only_applies_to_coin_name_and_puzzle_hash_additions() -> None:
    layout = CoinIndexLayout(ff_unspent=True, coin_parent=True, full_spent=True)
    keys = CoinWarmKeys(
        addition_ids=[_h("addition-id")],
        addition_puzzle_hashes=[_h("addition-ph")],
        ff_puzzle_hashes=[_h("ff-ph")],
        parent_ids=[_h("parent")],
        removal_ids=[_h("removal")],
    )
    probes, pass1_chunks = warm_probes(layout, keys)
    assert len(probes) == 7
    assert pass1_chunks == 5
    sibling = f"OFFSET {_SIBLING_LEAF_OFFSET}"
    assert [sibling in sql for sql, _ in probes] == [False] * pass1_chunks + [True, True]


@pytest.mark.anyio
async def test_layout_of_new_and_legacy_databases(tmp_path: Path) -> None:
    async with _file_db(tmp_path) as db_wrapper:
        async with CoinStore.managed(db_wrapper) as coin_store:
            assert coin_store.layout == CoinIndexLayout(ff_unspent=True, coin_parent=False, full_spent=False)
            assert coin_store._unspent_lineage_for_ph_idx == "coin_record_ph_ff_unspent_idx"
            assert not coin_store._has_coin_parent_index

    legacy_path = tmp_path / "legacy"
    legacy_path.mkdir()
    async with _warm_store(legacy_path, legacy=True) as (coin_store, warmer):
        assert coin_store.layout == warmer.layout == CoinIndexLayout(ff_unspent=True, coin_parent=True, full_spent=True)

    # a legacy database with coins never gets the ff unspent index
    old_path = tmp_path / "old"
    old_path.mkdir()
    with _sync_connection(old_path / "blockchain.sqlite") as conn:
        conn.executescript(LEGACY_SCHEMA)
        conn.execute("INSERT INTO coin_record VALUES(?, 1, 0, 0, ?, ?, ?, 0)", (_h("c"), _h("p"), _h("q"), b"\0" * 8))
        conn.commit()
    async with _file_db(old_path) as db_wrapper:
        async with CoinStore.managed(db_wrapper) as coin_store:
            assert coin_store.layout == CoinIndexLayout(ff_unspent=False, coin_parent=True, full_spent=True)
            assert coin_store._unspent_lineage_for_ph_idx == "coin_puzzle_hash"
            assert coin_store._has_coin_parent_index


COIN_RECORD_INDEXES = {
    # the coin_name primary key autoindex, used by the coin-name probe
    "sqlite_autoindex_coin_record_1",
    # deliberately not warmed: new rows append at its right edge, already cached
    "coin_confirmed_index",
    "coin_spent_index",
    "coin_puzzle_hash",
    "coin_parent_index",
    "coin_record_ph_ff_unspent_idx",
}


@pytest.mark.anyio
@pytest.mark.parametrize("legacy", [False, True])
async def test_all_coin_record_indexes_are_known(tmp_path: Path, legacy: bool) -> None:
    db_path = tmp_path / "blockchain.sqlite"
    if legacy:
        _create_heavy_db(db_path, legacy=True)
    else:
        async with _file_db(tmp_path) as db_wrapper:
            async with CoinStore.managed(db_wrapper) as coin_store:
                assert coin_store.layout == CoinIndexLayout(ff_unspent=True, coin_parent=False, full_spent=False)
    with _sync_connection(db_path) as conn:
        indexes = {row[1]: bool(row[4]) for row in conn.execute("PRAGMA index_list('coin_record')")}
    # any index on coin_record must be covered by warm_probes() or listed here
    assert set(indexes) <= COIN_RECORD_INDEXES
    assert "coin_confirmed_index" in indexes
    assert "sqlite_autoindex_coin_record_1" in indexes
    assert indexes["coin_spent_index"] is not legacy


@pytest.mark.anyio
@pytest.mark.parametrize("legacy", [False, True])
async def test_hint_warms_every_probe(tmp_path: Path, legacy: bool) -> None:
    async with _warm_store(tmp_path, legacy=legacy) as (coin_store, warmer):
        warmer.chunk_size = 8
        conds = _dust_conds("block", spends=6, outputs=40)
        keys = CoinWarmKeys.from_conds(conds)
        _hint(coin_store, conds, "block")
        job = _job(warmer, _key("block"))
        await _wait_done(job)
        assert job.complete
        assert job.probes == []
        assert job.chunks_total == len(warm_probes(warmer.layout, keys, 8)[0]) > 10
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
        try:
            await asyncio.wait_for(all_held.wait(), timeout=10)
            assert db_wrapper._read_connections.empty()

            def no_readers() -> None:
                raise AssertionError("warming must not use the reader pool")

            monkeypatch.setattr(db_wrapper, "reader", no_readers)
            monkeypatch.setattr(db_wrapper, "reader_no_transaction", no_readers)

            _hint(coin_store, _dust_conds("isolated"), "isolated")
            job = _job(warmer, _key("isolated"))
            await _wait_done(job)
            assert job.complete
            assert job.chunks_done > 1
        finally:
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

        def broken_warm(conds: SpendBundleConditions, key: HintKey) -> None:
            raise RuntimeError("broken warmer")

        monkeypatch.setattr(warmer, "warm", broken_warm)
        with caplog.at_level(logging.ERROR, logger="chia.full_node.coin_store"):
            assert coin_store.hint_new_block(_dust_conds("broken"), _transactions_info(_key("broken"))) is None  # type: ignore[func-returns-value]
        assert "coin store warm hint failed" in caplog.text
        assert "broken warmer" in caplog.text
        assert len(warmer._recent) == 0

        # missing spends or transactions_info are ignored without raising
        conds = _dust_conds("missing")
        coin_store.hint_new_block(None, _transactions_info(_key("missing")))
        coin_store.hint_new_block(conds, None)
        assert len(warmer._recent) == 0


@pytest.mark.anyio
async def test_hint_new_block_is_a_no_op_without_warm_readers(tmp_path: Path) -> None:
    async with contextlib.AsyncExitStack() as stack:
        in_memory = await stack.enter_async_context(
            DBWrapper2.managed(database=generate_in_memory_db_uri(), uri=True, db_version=2)
        )
        zero = await stack.enter_async_context(_file_db(tmp_path))
        for db_wrapper in (in_memory, zero):
            coin_store = await CoinStore.create(db_wrapper)
            assert coin_store._warmer is None
            tasks = asyncio.all_tasks()
            _hint(coin_store, _dust_conds("disabled"), "disabled")
            await coin_store.new_block(uint32(1), uint64(0), _reward_coins(), [], [])
            assert asyncio.all_tasks() == tasks
            await coin_store.close()


@pytest.mark.anyio
async def test_hints_after_close_or_with_closed_db_never_raise(tmp_path: Path) -> None:
    db_path = tmp_path / "blockchain.sqlite"
    _create_heavy_db(db_path, legacy=False)
    db_wrapper = await DBWrapper2.create(database=db_path, db_version=2, reader_count=1)
    async with CoinStoreWarmer.managed(db_path, 2, _layout()) as warmer:
        coin_store = await CoinStore.create(db_wrapper, warmer=warmer)
        # the wrong shutdown order: the db wrapper closes while the warm connections stay open
        await db_wrapper.close()
        _hint(coin_store, _dust_conds("closed-db"), "closed-db")
        job = _job(warmer, _key("closed-db"))
        await _wait_done(job)
        assert job.complete

        await coin_store.close()
        _hint(coin_store, _dust_conds("after-close"), "after-close")
        assert len(warmer._recent) == 0


@pytest.mark.anyio
async def test_nothing_to_warm(tmp_path: Path) -> None:
    async with _warm_store(tmp_path) as (coin_store, warmer):
        _hint(coin_store, _make_conds([]), "empty")
        assert len(warmer._recent) == 0


@pytest.mark.anyio
async def test_repeated_key_reuses_the_warm(tmp_path: Path) -> None:
    async with _warm_store(tmp_path, warm_readers=2) as (coin_store, warmer):
        warmer.chunk_size = 1
        await _set_warm_delay(warmer, 0.001)
        conds = _dust_conds("reused")
        # the unfinished block, its duplicate gossip, then the full block while the warm is in flight
        _hint(coin_store, conds, "reused")
        job = _job(warmer, _key("reused"))
        _hint(coin_store, conds, "reused")
        _hint(coin_store, conds, "reused")
        assert list(warmer._recent.values()) == [job]
        assert not job.done

        await _set_warm_delay(warmer, 0)
        await _wait_done(job)
        assert job.complete
        # and after it finished
        _hint(coin_store, conds, "reused")
        assert list(warmer._recent.values()) == [job]

        # a different generator is warmed separately
        _hint(coin_store, conds, "other")
        other = _job(warmer, _key("other"))
        assert other is not job
        await _wait_done(other)
        assert other.complete


@pytest.mark.anyio
async def test_new_block_logs_prewrite_completeness(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    heavy = [_h("heavy-coin", i) for i in range(30)]
    async with _warm_store(tmp_path, warm_readers=2) as (coin_store, warmer):
        warmer.chunk_size = 1
        complete_conds = _spend_conds(heavy[0:4])
        _hint(coin_store, complete_conds, "complete")
        complete_job = _job(warmer, _key("complete"))
        await _wait_done(complete_job)
        assert complete_job.complete

        pending_removals = heavy[10:14]
        pending_conds = _make_conds(
            [
                (
                    coin_id,
                    HEAVY_PH,
                    1000,
                    [(HEAVY_PH if o % 5 == 0 else _h("pending-out", i * 50 + o), 1) for o in range(50)]
                    + [(HEAVY_PH, 1000)],
                )
                for i, coin_id in enumerate(pending_removals)
            ]
        )
        await _set_warm_delay(warmer, 0.001)
        _hint(coin_store, pending_conds, "pending")
        pending_job = _job(warmer, _key("pending"))
        await time_out_assert(10, lambda: pending_job.chunks_done > 0)

        with caplog.at_level(logging.DEBUG, logger="chia.full_node.coin_store_warmer"):
            await coin_store.new_block(uint32(1), uint64(0), _reward_coins("one"), [], heavy[0:4])
            assert "coin store warm at new_block: height=1 hinted=True complete=True" in caplog.text
            await coin_store.new_block(uint32(2), uint64(0), _reward_coins("two"), [], pending_removals)
        assert "coin store warm at new_block: height=2 hinted=True complete=False" in caplog.text
        # writing does not stop or retire either warm
        assert _job(warmer, _key("complete")) is complete_job
        assert _job(warmer, _key("pending")) is pending_job

        await _set_warm_delay(warmer, 0)
        await _wait_done(pending_job)
        assert pending_job.complete
        for record in await coin_store.get_coin_records(heavy[0:4]):
            assert record.spent_block_index == 1


def _record_warm_queries(warmer: CoinStoreWarmer, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[bytes32]]]:
    executed: list[tuple[str, list[bytes32]]] = []
    for connection in warmer._connections:
        original = connection.execute_fetchall

        async def record(
            sql: str,
            params: list[bytes32],
            _original: Callable[[str, list[bytes32]], Awaitable[object]] = original,
        ) -> object:
            executed.append((sql, list(params)))
            return await _original(sql, params)

        monkeypatch.setattr(connection, "execute_fetchall", record)
    return executed


def _belongs(params: list[bytes32], keys: CoinWarmKeys) -> bool:
    pool = {
        *keys.addition_ids,
        *keys.addition_puzzle_hashes,
        *keys.ff_puzzle_hashes,
        *keys.parent_ids,
        *keys.removal_ids,
    }
    return len(params) > 0 and all(param in pool for param in params)


def _unique_spend_conds(seed: str, spends: int = 3, outputs: int = 10) -> SpendBundleConditions:
    """Spends with keys unique to this seed, so jobs can be told apart by params"""
    return _make_conds(
        [
            (
                _h(f"{seed}-spend", s),
                _h(f"{seed}-spend-ph", s),
                1000,
                [(_h(f"{seed}-out", s * outputs + o), 1) for o in range(outputs)],
            )
            for s in range(spends)
        ]
    )


@pytest.mark.anyio
async def test_pass_one_probes_run_before_sibling_probes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _warm_store(tmp_path) as (coin_store, warmer):
        warmer.chunk_size = 1
        executed = _record_warm_queries(warmer, monkeypatch)
        _hint(coin_store, _dust_conds("order", spends=3, outputs=20), "order")
        job = _job(warmer, _key("order"))
        await _wait_done(job)
        assert job.complete
        pass1 = [index for index, (sql, _) in enumerate(executed) if "OFFSET" not in sql]
        sibling = [index for index, (sql, _) in enumerate(executed) if "OFFSET" in sql]
        assert sibling
        assert max(pass1) < min(sibling)


@pytest.mark.anyio
async def test_new_block_during_pass_one_drops_sibling_probes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    heavy = [_h("heavy-coin", i) for i in range(30)]
    async with _warm_store(tmp_path, warm_readers=1) as (coin_store, warmer):
        warmer.chunk_size = 1
        conds = _spend_conds(heavy[10:14])
        (connection,) = warmer._connections
        original = connection.execute_fetchall
        executed: list[tuple[str, list[bytes32]]] = []
        pass1_started = 0
        blocked = asyncio.Event()
        release = asyncio.Event()

        async def gated(sql: str, params: list[bytes32]) -> object:
            nonlocal pass1_started
            executed.append((sql, list(params)))
            if "OFFSET" not in sql:
                pass1_started += 1
                if pass1_started == 2:
                    blocked.set()
                    await release.wait()
            return await original(sql, params)

        monkeypatch.setattr(connection, "execute_fetchall", gated)
        _hint(coin_store, conds, "drop-pass1")
        job = _job(warmer, _key("drop-pass1"))
        await asyncio.wait_for(blocked.wait(), timeout=10)
        assert 0 < job.chunks_done < job.pass1_chunks

        warmer.note_new_block(uint32(1), CoinWarmKeys.from_conds(conds).removal_ids)
        release.set()
        await _wait_done(job)

        assert job.complete
        assert job.chunks_total == job.chunks_done == job.pass1_chunks
        assert not any("OFFSET" in sql for sql, _ in executed)


@pytest.mark.anyio
async def test_new_block_during_pass_two_drops_unstarted_sibling_probes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    heavy = [_h("heavy-coin", i) for i in range(30)]
    async with _warm_store(tmp_path, warm_readers=1) as (coin_store, warmer):
        warmer.chunk_size = 1
        conds = _spend_conds(heavy[10:14])
        (connection,) = warmer._connections
        original = connection.execute_fetchall
        executed: list[tuple[str, list[bytes32]]] = []
        sibling_started = asyncio.Event()
        release = asyncio.Event()

        async def gated(sql: str, params: list[bytes32]) -> object:
            executed.append((sql, list(params)))
            if "OFFSET" in sql:
                sibling_started.set()
                await release.wait()
            return await original(sql, params)

        monkeypatch.setattr(connection, "execute_fetchall", gated)
        _hint(coin_store, conds, "drop-pass2")
        job = _job(warmer, _key("drop-pass2"))
        await asyncio.wait_for(sibling_started.wait(), timeout=10)
        assert job.chunks_done == job.pass1_chunks
        total_siblings = len(job.probes) - job.pass1_chunks
        assert total_siblings > 1

        warmer.note_new_block(uint32(1), CoinWarmKeys.from_conds(conds).removal_ids)
        release.set()
        await _wait_done(job)

        assert job.complete
        assert len([sql for sql, _ in executed if "OFFSET" in sql]) == 1 < total_siblings
        assert job.chunks_total == job.chunks_done == job.pass1_chunks + 1


@pytest.mark.anyio
async def test_note_new_block_trims_sibling_probes_of_every_matching_warm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _warm_store(tmp_path, warm_readers=1) as (coin_store, warmer):
        warmer.chunk_size = 1
        # two different hint keys warm the same spent coins
        conds = _unique_spend_conds("shared")
        removals = CoinWarmKeys.from_conds(conds).removal_ids
        (connection,) = warmer._connections
        original = connection.execute_fetchall
        started = asyncio.Event()
        release = asyncio.Event()

        async def gated(sql: str, params: list[bytes32]) -> object:
            started.set()
            await release.wait()
            return await original(sql, params)

        monkeypatch.setattr(connection, "execute_fetchall", gated)
        _hint(coin_store, conds, "shared-a")
        _hint(coin_store, conds, "shared-b")
        first = _job(warmer, _key("shared-a"))
        second = _job(warmer, _key("shared-b"))
        await asyncio.wait_for(started.wait(), timeout=10)
        assert first.chunks_total > first.pass1_chunks
        assert second.chunks_total > second.pass1_chunks

        warmer.note_new_block(uint32(1), removals)
        release.set()
        await _wait_done(first)
        await _wait_done(second)

        assert first.complete and second.complete
        assert first.chunks_total == first.pass1_chunks
        assert second.chunks_total == second.pass1_chunks


@pytest.mark.anyio
async def test_newer_pass_one_probes_run_before_older_sibling_probes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _warm_store(tmp_path, warm_readers=1) as (coin_store, warmer):
        warmer.chunk_size = 1
        older_conds = _unique_spend_conds("older")
        newer_conds = _unique_spend_conds("newer")
        older_keys = CoinWarmKeys.from_conds(older_conds)
        newer_keys = CoinWarmKeys.from_conds(newer_conds)
        (connection,) = warmer._connections
        original = connection.execute_fetchall
        executed: list[tuple[str, list[bytes32]]] = []
        sibling_started = asyncio.Event()
        release = asyncio.Event()

        async def gated(sql: str, params: list[bytes32]) -> object:
            executed.append((sql, list(params)))
            if "OFFSET" in sql and _belongs(params, older_keys):
                sibling_started.set()
                await release.wait()
            return await original(sql, params)

        monkeypatch.setattr(connection, "execute_fetchall", gated)
        _hint(coin_store, older_conds, "older")
        older = _job(warmer, _key("older"))
        await asyncio.wait_for(sibling_started.wait(), timeout=10)
        assert older.chunks_done == older.pass1_chunks
        gated_index = max(
            index for index, (sql, params) in enumerate(executed) if "OFFSET" in sql and _belongs(params, older_keys)
        )

        _hint(coin_store, newer_conds, "newer")
        newer = _job(warmer, _key("newer"))
        release.set()
        await _wait_done(older)
        await _wait_done(newer)

        assert older.complete and newer.complete
        newer_pass1 = [
            index
            for index, (sql, params) in enumerate(executed)
            if "OFFSET" not in sql and _belongs(params, newer_keys)
        ]
        older_pass2_after = [
            index
            for index, (sql, params) in enumerate(executed)
            if index > gated_index and "OFFSET" in sql and _belongs(params, older_keys)
        ]
        assert newer_pass1 and older_pass2_after
        assert max(newer_pass1) < min(older_pass2_after)


@pytest.mark.anyio
async def test_all_exact_probes_run_before_any_sibling_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _warm_store(tmp_path, warm_readers=1) as (coin_store, warmer):
        warmer.chunk_size = 1
        executed = _record_warm_queries(warmer, monkeypatch)
        seeds = [f"order{i}" for i in range(warmer.max_running + 1)]
        for seed in seeds:
            _hint(coin_store, _unique_spend_conds(seed), seed)
        for job in [_job(warmer, _key(seed)) for seed in seeds]:
            await _wait_done(job)
        sibling = ["OFFSET" in sql for sql, _ in executed]
        assert True in sibling
        assert sibling == sorted(sibling)


@pytest.mark.anyio
async def test_only_newest_three_warms_are_served(tmp_path: Path) -> None:
    async with _warm_store(tmp_path) as (coin_store, warmer):
        seeds = [f"run{i}" for i in range(warmer.max_running + 2)]
        for seed in seeds:
            _hint(coin_store, _dust_conds(seed, spends=1, outputs=2), seed)
        jobs = [_job(warmer, _key(seed)) for seed in seeds]
        # all hints were queued before any await, so nothing has been served yet
        assert all(job.chunks_done == 0 and job.next_probe == 0 for job in jobs)
        for job in jobs[-warmer.max_running :]:
            await _wait_done(job)
            assert job.complete
        # once the newest unfinished window drains, the older unfinished warms
        # become the newest unfinished ones and are served too
        for job in jobs[: -warmer.max_running]:
            await _wait_done(job)
            assert job.complete


@pytest.mark.anyio
async def test_recent_warms_expire(tmp_path: Path) -> None:
    async with _warm_store(tmp_path) as (coin_store, warmer):
        warmer.max_recent = 3
        conds = _dust_conds("expire", spends=1, outputs=2)
        for i in range(5):
            _hint(coin_store, conds, f"r{i}")
            await _wait_done(_job(warmer, _key(f"r{i}")))
        assert list(warmer._recent) == [_key(f"r{i}") for i in range(2, 5)]

        # past the TTL a warm isn't reused
        old = _job(warmer, _key("r4"))
        for job in warmer._recent.values():
            job.started -= warmer.recent_ttl + 1
        _hint(coin_store, conds, "r4")
        assert list(warmer._recent) == [_key("r4")]
        assert _job(warmer, _key("r4")) is not old
        await _wait_done(_job(warmer, _key("r4")))


@pytest.mark.anyio
async def test_failed_warm_is_logged_and_retried(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    async with _warm_store(tmp_path) as (coin_store, warmer):
        correct_layout = warmer.layout
        # this database has no coin_parent_index, so its probe fails
        warmer.layout = CoinIndexLayout(ff_unspent=True, coin_parent=True, full_spent=False)
        with caplog.at_level(logging.WARNING, logger="chia.full_node.coin_store_warmer"):
            _hint(coin_store, _dust_conds("failing"), "failing")
            job = _job(warmer, _key("failing"))
            await _wait_done(job)
        assert job.failed
        assert not job.complete
        assert _key("failing") not in warmer._recent
        assert "coin store warm query failed" in caplog.text

        # dropping the failed key lets a later hint retry it
        warmer.layout = correct_layout
        _hint(coin_store, _dust_conds("failing"), "failing")
        again = _job(warmer, _key("failing"))
        assert again is not job
        await _wait_done(again)
        assert again.complete
        assert all(connection._running for connection in warmer._connections)


@pytest.mark.anyio
async def test_unexpected_query_error_is_logged_and_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async with _warm_store(tmp_path, warm_readers=1) as (coin_store, warmer):
        (connection,) = warmer._connections
        original = connection.execute_fetchall
        calls = 0

        async def flaky_execute_fetchall(sql: str, params: list[bytes32]) -> object:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("broken query")
            return await original(sql, params)

        monkeypatch.setattr(connection, "execute_fetchall", flaky_execute_fetchall)
        with caplog.at_level(logging.ERROR, logger="chia.full_node.coin_store_warmer"):
            _hint(coin_store, _dust_conds("unexpected"), "unexpected")
            job = _job(warmer, _key("unexpected"))
            await _wait_done(job)
        assert job.failed
        assert not job.complete
        assert job.chunks_done == 0
        assert _key("unexpected") not in warmer._recent
        (record,) = [r for r in caplog.records if r.getMessage() == "coin store warm failed"]
        assert record.levelno == logging.ERROR
        assert record.exc_info is not None
        assert isinstance(record.exc_info[1], RuntimeError)
        assert "broken query" in caplog.text

        # the worker survived, and a later hint of the dropped key retries it
        _hint(coin_store, _dust_conds("unexpected"), "unexpected")
        again = _job(warmer, _key("unexpected"))
        assert again is not job
        await _wait_done(again)
        assert again.complete
        assert not any(worker.done() for worker in warmer._workers)


@pytest.mark.anyio
async def test_spends_without_probes_finish_immediately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async with _warm_store(tmp_path) as (coin_store, warmer):
        # every spend has a removal probe, so no real layout yields zero probes
        monkeypatch.setattr(coin_store_warmer, "warm_probes", lambda *args: ([], 0))
        with caplog.at_level(logging.DEBUG, logger="chia.full_node.coin_store_warmer"):
            _hint(coin_store, _dust_conds("no-probes", spends=1, outputs=2), "no-probes")
        job = _job(warmer, _key("no-probes"))
        # finished synchronously, without a worker
        assert job.done
        assert not job.failed
        assert job.chunks_total == job.chunks_done == 0
        assert job.probes == []
        # with no chunks warmed, the warm is not complete
        assert not job.complete
        (record,) = [r for r in caplog.records if r.getMessage().startswith("coin store warm finished:")]
        assert record.levelno == logging.DEBUG
        assert "complete=False" in record.getMessage()
        assert "chunks=0/0" in record.getMessage()
        assert warmer._next_job() is None

        # a repeat hint reuses it, and it doesn't hold back later warms
        _hint(coin_store, _dust_conds("no-probes", spends=1, outputs=2), "no-probes")
        assert list(warmer._recent.values()) == [job]
        monkeypatch.undo()
        _hint(coin_store, _dust_conds("after", spends=1, outputs=2), "after")
        after = _job(warmer, _key("after"))
        await _wait_done(after)
        assert after.complete
        assert _job(warmer, _key("no-probes")) is job


@pytest.mark.anyio
async def test_managed_drains_warms_before_connections_close(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    db_path = tmp_path / "blockchain.sqlite"
    _create_heavy_db(db_path, legacy=False)
    with caplog.at_level(logging.DEBUG):
        async with _file_db(tmp_path) as db_wrapper:
            async with CoinStoreWarmer.managed(db_path, 3, _layout()) as warmer:
                connections = warmer._connections
                await _set_warm_delay(warmer, 0.001)
                async with CoinStore.managed(db_wrapper, warmer=warmer) as coin_store:
                    warmer.chunk_size = 1
                    _hint(coin_store, _dust_conds("closing"), "closing")
                    job = _job(warmer, _key("closing"))
                    await time_out_assert(10, lambda: job.chunks_done > 0)
                # CoinStore.close() stopped the workers and waited for in-flight probes
                assert not job.failed
                assert job.chunks_done < job.chunks_total
                assert len(warmer._recent) == 0
            for connection in connections:
                assert not connection._running
                assert connection._connection is None
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert not any(task.get_name() == "coin_store_warm" for task in asyncio.all_tasks())


@pytest.mark.limit_consensus_modes(reason="save time")
@pytest.mark.anyio
async def test_cancel_add_block_after_hint_keeps_state_consistent(
    tmp_path: Path, bt: BlockTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    wallet = WalletTool(bt.constants)
    reward_ph = wallet.get_new_puzzlehash()
    blocks = bt.get_consecutive_blocks(
        6, farmer_reward_puzzle_hash=reward_ph, pool_reward_puzzle_hash=reward_ph, guarantee_transaction_block=True
    )
    coin = next(c for c in blocks[-2].get_included_reward_coins() if c.puzzle_hash == reward_ph)
    spend_bundle = wallet.generate_signed_transaction(uint64(1000), wallet.get_new_puzzlehash(), coin)
    blocks = bt.get_consecutive_blocks(1, blocks, guarantee_transaction_block=True, transaction_data=spend_bundle)
    last = blocks[-1]
    assert last.transactions_info is not None
    key = (last.transactions_info.generator_root, last.transactions_info.generator_refs_root)

    async with _file_db(tmp_path) as db_wrapper:
        block_store = await BlockStore.create(db_wrapper)
        layout = await CoinStore.ensure_schema(db_wrapper)
        async with CoinStoreWarmer.managed(tmp_path / "blockchain.sqlite", 2, layout) as warmer:
            async with CoinStore.managed(
                db_wrapper, block_store=block_store, warmer=warmer, layout=layout
            ) as coin_store:
                height_map = await BlockHeightMap.create(tmp_path, db_wrapper)
                chain = await Blockchain.create(coin_store, block_store, height_map, bt.constants, InlineExecutor())
                for block in blocks[:-1]:
                    await _validate_and_add_block(chain, block)
                assert chain.get_peak_height() == last.height - 1

                body_started = asyncio.Event()
                never = asyncio.Event()

                async def wait_in_body(*args: object, **kwargs: object) -> None:
                    body_started.set()
                    await never.wait()

                monkeypatch.setattr(blockchain_module, "validate_block_body", wait_in_body)
                fork_info = ForkInfo(last.height - 1, last.height - 1, last.prev_header_hash)
                task = create_referenced_task(_validate_and_add_block(chain, last, fork_info=fork_info))
                await asyncio.wait_for(body_started.wait(), timeout=10)
                # the hint ran just before body validation
                assert key in warmer._recent
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

                # cancellation left the chain, coin store and fork state untouched
                assert chain.get_peak_height() == last.height - 1
                record = await coin_store.get_coin_record(coin.name())
                assert record is not None and not record.spent
                assert fork_info.peak_height == last.height - 1
                assert fork_info.block_hashes == []
                assert fork_info.additions_since_fork == {}
                assert fork_info.removals_since_fork == {}

                monkeypatch.undo()
                await _validate_and_add_block(chain, last, fork_info=fork_info)
                assert chain.get_peak_height() == last.height
                record = await coin_store.get_coin_record(coin.name())
                assert record is not None and record.spent
                chain.shut_down()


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
    last = blocks[-1]
    assert last.transactions_info is not None
    key = (last.transactions_info.generator_root, last.transactions_info.generator_refs_root)
    async with _file_db(tmp_path) as db_wrapper:
        block_store = await BlockStore.create(db_wrapper)
        layout = await CoinStore.ensure_schema(db_wrapper)
        async with CoinStoreWarmer.managed(tmp_path / "blockchain.sqlite", 4, layout) as warmer:
            async with CoinStore.managed(
                db_wrapper, block_store=block_store, warmer=warmer, layout=layout
            ) as coin_store:
                height_map = await BlockHeightMap.create(tmp_path, db_wrapper)
                chain = await Blockchain.create(coin_store, block_store, height_map, bt.constants, InlineExecutor())
                with caplog.at_level(logging.DEBUG, logger="chia.full_node.coin_store_warmer"):
                    for block in blocks:
                        await _validate_and_add_block(chain, block)
                    await time_out_assert(10, lambda: warmer._recent[key].done)
                chain.shut_down()
                peak = chain.get_peak()
                assert peak is not None and peak.height == len(blocks) - 1
                # writing the block logged whether its warm had already finished
                prewrite = [
                    r.getMessage()
                    for r in caplog.records
                    if r.getMessage().startswith("coin store warm at new_block: height=")
                    and f"height={last.height} " in r.getMessage()
                ]
                assert len(prewrite) == 1
                assert "hinted=True" in prewrite[0]
                # only the block with spends had anything to warm, and its warm logged finishing
                finished = [
                    r.getMessage() for r in caplog.records if r.getMessage().startswith("coin store warm finished:")
                ]
                assert len(finished) == 1
                assert "complete=True" in finished[0]
                assert warmer._recent[key].complete
                record = await coin_store.get_coin_record(coin.name())
                assert record is not None and record.spent


@pytest.mark.anyio
async def test_warm_finished_log_levels(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    async with _warm_store(tmp_path) as (coin_store, warmer):
        with caplog.at_level(logging.DEBUG, logger="chia.full_node.coin_store_warmer"):
            for seed, outputs, level in [("small", 10, logging.DEBUG), ("dust", LOG_INFO_MIN_KEYS, logging.INFO)]:
                caplog.clear()
                conds = _dust_conds(seed, spends=1, outputs=outputs)
                _hint(coin_store, conds, seed)
                job = _job(warmer, _key(seed))
                await _wait_done(job)
                (record,) = [r for r in caplog.records if r.getMessage().startswith("coin store warm finished:")]
                assert record.levelno == level
                assert "complete=True" in record.getMessage()
                assert f"chunks={job.chunks_total}/{job.chunks_total}" in record.getMessage()


@pytest.mark.anyio
async def test_new_block_log_levels(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    async with _warm_store(tmp_path) as (coin_store, warmer):
        small_removal = _h("small-spend")
        small_conds = _make_conds([(small_removal, HEAVY_PH, 1000, [(HEAVY_PH, 1000)])])
        large_removal = _h("large-spend")
        large_conds = _make_conds(
            [
                (
                    large_removal,
                    HEAVY_PH,
                    1000,
                    [(HEAVY_PH if o % 5 == 0 else _h("large-out", o), 1) for o in range(700)] + [(HEAVY_PH, 1000)],
                )
            ]
        )
        _hint(coin_store, small_conds, "small")
        _hint(coin_store, large_conds, "large")
        small_job = _job(warmer, _key("small"))
        large_job = _job(warmer, _key("large"))
        await _wait_done(small_job)
        await _wait_done(large_job)
        assert small_job.names + small_job.puzzle_hashes < LOG_INFO_MIN_KEYS
        assert large_job.names + large_job.puzzle_hashes >= LOG_INFO_MIN_KEYS
        with caplog.at_level(logging.DEBUG, logger="chia.full_node.coin_store_warmer"):
            warmer.note_new_block(uint32(1), [small_removal])
            warmer.note_new_block(uint32(2), [large_removal])
            warmer.note_new_block(uint32(3), [_h("unmatched")])
        records = [r for r in caplog.records if r.getMessage().startswith("coin store warm at new_block:")]
        assert [r.levelno for r in records] == [logging.DEBUG, logging.INFO, logging.DEBUG]
        assert "height=1 hinted=True" in records[0].getMessage()
        assert "height=2 hinted=True" in records[1].getMessage()
        assert "height=3 hinted=False" in records[2].getMessage()


@pytest.mark.anyio
async def test_managed_opens_and_logs_to_log_path(tmp_path: Path) -> None:
    db_path = tmp_path / "blockchain.sqlite"
    _create_heavy_db(db_path, legacy=False)
    log_path = tmp_path / "logs" / "sql.log"
    async with _file_db(tmp_path) as db_wrapper:
        async with CoinStoreWarmer.managed(db_path, 2, _layout(), log_path=log_path) as warmer:
            async with CoinStore.managed(db_wrapper, warmer=warmer) as coin_store:
                _hint(coin_store, _dust_conds("logged"), "logged")
                await _wait_done(_job(warmer, _key("logged")))
    log_text = log_path.read_text(encoding="utf-8")
    assert "warm-0" in log_text
    assert "SELECT count((SELECT rowid FROM coin_record" in log_text


@pytest.mark.anyio
async def test_sqlite_node_stores_logs_warm_queries(tmp_path: Path) -> None:
    (tmp_path / "log").mkdir()
    config = {
        "database_path": str(tmp_path / "blockchain.sqlite"),
        "selected_network": "testnet11",
        "log_sqlite_cmds": True,
        "db_readers": 1,
        "db_warm_readers": 2,
    }
    async with sqlite_node_stores(config, tmp_path)() as stores:
        coin_store = stores.coin_store
        assert isinstance(coin_store, CoinStore)
        assert coin_store._warmer is not None
        _hint(coin_store, _dust_conds("sqlite-log"), "sqlite-log")
        job = _job(coin_store._warmer, _key("sqlite-log"))
        await _wait_done(job)
        assert job.complete
    log_text = (tmp_path / "log" / "sql.log").read_text(encoding="utf-8")
    assert "warm-0" in log_text
    assert "SELECT count((SELECT rowid FROM coin_record" in log_text


@pytest.mark.anyio
async def test_repeat_hint_refreshes_an_unfinished_warm(tmp_path: Path) -> None:
    async with _warm_store(tmp_path, warm_readers=2) as (coin_store, warmer):
        warmer.max_running = 1
        warmer.chunk_size = 1
        await _set_warm_delay(warmer, 0.002)
        a_conds = _dust_conds("a", spends=2, outputs=20)
        _hint(coin_store, a_conds, "a")
        a = _job(warmer, _key("a"))
        await time_out_assert(10, lambda: a.chunks_done > 0)

        # B is newer, so the newest unfinished window holds only B and A stalls
        b_conds = _dust_conds("b", spends=4, outputs=50)
        _hint(coin_store, b_conds, "b")
        b = _job(warmer, _key("b"))
        await time_out_assert(10, lambda: b.chunks_done > 0)
        assert not a.done
        assert warmer._next_job() is b

        # re-hinting A refreshes its recency and moves it back into the window
        _hint(coin_store, a_conds, "a")
        assert list(warmer._recent) == [_key("b"), _key("a")]
        assert warmer._next_job() is a
        await _set_warm_delay(warmer, 0)
        await _wait_done(a)
        assert a.complete


@pytest.mark.anyio
async def test_finished_warms_do_not_block_an_older_unfinished_warm(tmp_path: Path) -> None:
    async with _warm_store(tmp_path) as (coin_store, warmer):
        warmer.chunk_size = 1
        await _set_warm_delay(warmer, 0.002)
        _hint(coin_store, _dust_conds("older", spends=2, outputs=20), "older")
        older = _job(warmer, _key("older"))
        await time_out_assert(10, lambda: older.chunks_done > 0)

        # newer warms fill the newest window, so the older warm is unscheduled
        newer = [f"newer{i}" for i in range(warmer.max_running)]
        for seed in newer:
            _hint(coin_store, _dust_conds(seed, spends=1, outputs=2), seed)
        await _set_warm_delay(warmer, 0)
        for seed in newer:
            await _wait_done(_job(warmer, _key(seed)))

        # the finished newer warms stay recent, but must not block the older one
        await _wait_done(older)
        assert older.complete


@pytest.mark.anyio
async def test_expired_recent_warm_is_pruned_out_of_order(tmp_path: Path) -> None:
    async with _warm_store(tmp_path) as (coin_store, warmer):
        warmer.chunk_size = 1
        conds = _dust_conds("ttl", spends=2, outputs=10)
        _hint(coin_store, conds, "older")
        older = _job(warmer, _key("older"))
        _hint(coin_store, conds, "newer")
        # re-hinting the unfinished older job moves it to the newest end
        _hint(coin_store, conds, "older")
        assert list(warmer._recent) == [_key("newer"), _key("older")]

        older.started -= warmer.recent_ttl + 1
        # _prune scans every entry, not just the first in recency order
        _hint(coin_store, _dust_conds("pruner", spends=1, outputs=2), "pruner")
        assert _key("older") not in warmer._recent
        assert _key("newer") in warmer._recent
        await _wait_done(_job(warmer, _key("newer")))


@pytest.mark.anyio
async def test_close_waits_for_workers_when_cancelled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "blockchain.sqlite"
    _create_heavy_db(db_path, legacy=False)
    async with _file_db(tmp_path) as db_wrapper:
        async with CoinStoreWarmer.managed(db_path, 2, _layout()) as warmer:
            async with CoinStore.managed(db_wrapper, warmer=warmer) as coin_store:
                warmer.chunk_size = 1
                started = asyncio.Event()
                release = asyncio.Event()
                for connection in warmer._connections:
                    original = connection.execute_fetchall

                    async def hold(
                        sql: str,
                        params: list[bytes32],
                        _original: Callable[[str, list[bytes32]], Awaitable[object]] = original,
                    ) -> object:
                        started.set()
                        await release.wait()
                        return await _original(sql, params)

                    monkeypatch.setattr(connection, "execute_fetchall", hold)
                _hint(coin_store, _dust_conds("closing", spends=2, outputs=10), "closing")
                await asyncio.wait_for(started.wait(), timeout=10)
                workers = list(warmer._workers)

                close_task = create_referenced_task(warmer.close())
                await time_out_assert(10, lambda: warmer._closed)
                close_task.cancel()
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await close_task

                # the workers finished normally instead of being cancelled
                assert all(worker.done() for worker in workers)
                assert not any(worker.cancelled() for worker in workers)
                assert len(warmer._recent) == 0


@pytest.mark.anyio
@pytest.mark.parametrize("exception", [sqlite3.OperationalError("boom"), OSError("boom")])
async def test_sqlite_node_stores_survives_warmer_setup_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    exception: Exception,
) -> None:
    (tmp_path / "log").mkdir()

    async def wal(db_path: Path) -> bool:
        return True

    def broken_managed(*args: object, **kwargs: object) -> None:
        raise exception

    monkeypatch.setattr(sqlite_stores, "_journal_mode_is_wal", wal)
    monkeypatch.setattr(CoinStoreWarmer, "managed", broken_managed)
    config = {
        "database_path": str(tmp_path / "blockchain.sqlite"),
        "selected_network": "testnet11",
        "db_readers": 1,
        "db_warm_readers": 2,
    }
    with caplog.at_level(logging.WARNING, logger="chia.full_node.sqlite_stores"):
        async with sqlite_node_stores(config, tmp_path)() as stores:
            assert isinstance(stores.coin_store, CoinStore)
            assert stores.coin_store._warmer is None
    assert "coin store warming disabled, continuing without it" in caplog.text


@pytest.mark.anyio
async def test_sqlite_node_stores_survives_journal_mode_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "log").mkdir()

    async def broken_journal_mode(db_path: Path) -> bool:
        raise sqlite3.OperationalError("boom")

    monkeypatch.setattr(sqlite_stores, "_journal_mode_is_wal", broken_journal_mode)
    config = {
        "database_path": str(tmp_path / "blockchain.sqlite"),
        "selected_network": "testnet11",
        "db_readers": 1,
        "db_warm_readers": 2,
    }
    with caplog.at_level(logging.WARNING, logger="chia.full_node.sqlite_stores"):
        async with sqlite_node_stores(config, tmp_path)() as stores:
            coin_store = stores.coin_store
            assert isinstance(coin_store, CoinStore)
            assert coin_store._warmer is None
    assert "coin store warming disabled, continuing without it" in caplog.text


def test_is_plain_database_file_checks_raw_config_string() -> None:
    assert _is_plain_database_file("blockchain.sqlite")
    assert _is_plain_database_file("db/blockchain.sqlite")
    assert not _is_plain_database_file("")
    assert not _is_plain_database_file(":memory:")
    assert not _is_plain_database_file("file:blockchain.sqlite?mode=memory")


@pytest.mark.anyio
async def test_worker_survives_unexpected_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async with _warm_store(tmp_path) as (coin_store, warmer):
        original = warmer._next_job
        calls = 0

        def flaky_next_job() -> _WarmJob | None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("broken dispatch")
            return original()

        monkeypatch.setattr(warmer, "_next_job", flaky_next_job)
        with caplog.at_level(logging.ERROR, logger="chia.full_node.coin_store_warmer"):
            _hint(coin_store, _dust_conds("survives", spends=1, outputs=2), "survives")
            job = _job(warmer, _key("survives"))
            await _wait_done(job)
        assert job.complete
        assert "coin store warm worker error" in caplog.text
        assert "broken dispatch" in caplog.text
