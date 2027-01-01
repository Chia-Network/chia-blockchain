from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from chia_rs import ConsensusConstants, FullBlock
from chia_rs.sized_bytes import bytes32
from click.testing import CliRunner

from chia._tests.blockchain.blockchain_test_utils import _validate_and_add_block
from chia.cmds import db_rollback_func as rollback_module
from chia.cmds.chia import cli
from chia.cmds.db_rollback_func import db_rollback_func, rollback_db
from chia.consensus.block_height_map import SesCache
from chia.consensus.blockchain import Blockchain
from chia.full_node.sqlite_stores import sqlite_node_stores
from chia.full_node.start_full_node import SERVICE_NAME
from chia.simulator.block_tools import BlockTools
from chia.util.config import load_config
from chia.util.files import write_file_async
from chia.util.inline_executor import InlineExecutor
from chia.util.lock import Lockfile, LockfileError, service_launch_lock_path
from chia.util.path import path_from_root

pytestmark = pytest.mark.limit_consensus_modes(reason="the database schema is the same in all modes")

NUM_BLOCKS = 20
CHAIN_TABLES = ("full_blocks", "current_peak", "coin_record")
ALL_TABLES = (*CHAIN_TABLES, "hints", "sub_epoch_segments_v3", "database_version")


def dump(db_path: Path, tables: tuple[str, ...] = ALL_TABLES) -> dict[str, list[tuple[object, ...]]]:
    with closing(sqlite3.connect(db_path)) as conn:
        return {table: sorted(conn.execute(f"SELECT * FROM {table}"), key=repr) for table in tables}


async def add_blocks(db_path: Path, blocks: list[FullBlock], constants: ConsensusConstants) -> None:
    # open the database, and the caches next to it, the way the full node does
    config = {"database_path": str(db_path), "selected_network": "mainnet"}
    async with sqlite_node_stores(config, db_path.parent)() as stores:
        blockchain = await Blockchain.create(
            stores.coin_store, stores.block_store, stores.height_map, constants, InlineExecutor()
        )
        for block in blocks:
            await _validate_and_add_block(blockchain, block)


def add_orphans_hints_and_segments(db_path: Path) -> None:
    with closing(sqlite3.connect(db_path)) as conn, conn:
        # one orphan per height
        conn.execute(
            "INSERT INTO full_blocks SELECT CAST('orphan' || height AS BLOB), prev_hash, height, sub_epoch_summary, "
            "is_fully_compactified, 0, block, block_record FROM full_blocks"
        )
        conn.execute("INSERT INTO hints SELECT coin_name, puzzle_hash FROM coin_record")
        conn.execute("INSERT INTO sub_epoch_segments_v3 SELECT header_hash, prev_hash FROM full_blocks")


@pytest.fixture(name="blocks", scope="module")
def blocks_fixture(bt: BlockTools) -> list[FullBlock]:
    return bt.get_consecutive_blocks(NUM_BLOCKS, guarantee_transaction_block=True, include_transactions=True)


@pytest.fixture(name="db_path")
async def db_path_fixture(
    root_path_populated_with_config: Path, blocks: list[FullBlock], blockchain_constants: ConsensusConstants
) -> Path:
    root_path = root_path_populated_with_config
    config = load_config(root_path, "config.yaml", "full_node")
    path = path_from_root(root_path, config["database_path"].replace("CHALLENGE", config["selected_network"]))
    path.parent.mkdir(parents=True)
    await add_blocks(path, blocks, blockchain_constants)
    add_orphans_hints_and_segments(path)
    return path


@pytest.mark.anyio
@pytest.mark.parametrize("blocks_back", [1, 9, NUM_BLOCKS - 1])
@pytest.mark.parametrize("blocks_per_step", [3, 1000])
async def test_rollback(
    db_path: Path,
    tmp_path: Path,
    blocks: list[FullBlock],
    blockchain_constants: ConsensusConstants,
    monkeypatch: pytest.MonkeyPatch,
    blocks_back: int,
    blocks_per_step: int,
) -> None:
    monkeypatch.setattr(rollback_module, "BLOCKS_PER_STEP", blocks_per_step)
    full_chain = dump(db_path, ("coin_record", "current_peak"))

    # a database that never had the removed blocks
    expected_path = tmp_path / "expected.sqlite"
    await add_blocks(expected_path, blocks[:-blocks_back], blockchain_constants)
    add_orphans_hints_and_segments(expected_path)

    await rollback_db(db_path, blocks_back=blocks_back)
    assert dump(db_path) == dump(expected_path)

    # the full node can start from the new peak, and sync the removed blocks
    await add_blocks(db_path, blocks[-blocks_back:], blockchain_constants)
    assert dump(db_path, ("coin_record", "current_peak")) == full_chain


@pytest.mark.anyio
async def test_rollback_removes_stale_sub_epoch_summaries(
    tmp_path: Path,
    default_400_blocks: list[FullBlock],
    blockchain_constants: ConsensusConstants,
) -> None:
    db_path = tmp_path / "blockchain.sqlite"
    config = {"database_path": str(db_path), "selected_network": "mainnet"}

    async with sqlite_node_stores(config, tmp_path)() as stores:
        blockchain = await Blockchain.create(
            stores.coin_store, stores.block_store, stores.height_map, blockchain_constants, InlineExecutor()
        )
        for block in default_400_blocks:
            await _validate_and_add_block(blockchain, block)
        peak_height = default_400_blocks[-1].height
        ses_heights = stores.height_map.get_ses_heights()
        assert len(ses_heights) >= 2
        stale_height = ses_heights[-1]
        await write_file_async(
            tmp_path / "sub-epoch-summaries",
            bytes(SesCache([(h, bytes(stores.height_map.get_ses(h))) for h in ses_heights])),
        )

    original = dump(db_path, ("current_peak", "coin_record"))
    target_height = int(stale_height) - 1
    await rollback_db(db_path, blocks_back=int(peak_height) - target_height)

    async with sqlite_node_stores(config, tmp_path)() as stores:
        new_ses_heights = stores.height_map.get_ses_heights()
        assert all(h <= target_height for h in new_ses_heights)
        assert new_ses_heights == ses_heights[:-1]
        blockchain = await Blockchain.create(
            stores.coin_store, stores.block_store, stores.height_map, blockchain_constants, InlineExecutor()
        )
        for block in default_400_blocks[target_height + 1 :]:
            await _validate_and_add_block(blockchain, block)

    assert dump(db_path, ("current_peak", "coin_record")) == original


def test_fast_forward_singleton_stays_eligible(root_path_populated_with_config: Path, db_path: Path) -> None:
    # the child has the puzzle hash and amount of its spent parent, and is itself spent by the last block
    parent, child, puzzle_hash = (bytes32([i] * 32) for i in range(3))
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.executemany(
            "INSERT INTO coin_record VALUES(?, ?, ?, 0, ?, ?, ?, 0)",
            [
                (parent, 1, 2, puzzle_hash, bytes32.zeros, bytes(8)),
                (child, 2, NUM_BLOCKS - 1, puzzle_hash, parent, bytes(8)),
            ],
        )
    db_rollback_func(root_path_populated_with_config, blocks_back=1)
    with closing(sqlite3.connect(db_path)) as conn:
        # -1 rather than 0, see CoinStore.rollback_to_block()
        assert conn.execute("SELECT spent_index FROM coin_record WHERE coin_name=?", (child,)).fetchone() == (-1,)


@pytest.mark.parametrize(
    "sql, message",
    [
        ("UPDATE database_version SET version=1", "does not support database schema v1"),
        ("DELETE FROM current_peak", "missing the peak block"),
        ("DELETE FROM full_blocks WHERE height=19", "missing the peak block"),
        ("DELETE FROM full_blocks WHERE height=17 AND in_main_chain=1", "at height 17, found 0"),
        # fails part way through the rollback
        (
            "CREATE TRIGGER fail BEFORE DELETE ON full_blocks BEGIN SELECT RAISE(ABORT, 'disk on fire'); END",
            "disk on fire. No blocks were removed",
        ),
    ],
)
def test_failure_leaves_db_unchanged(
    root_path_populated_with_config: Path, db_path: Path, sql: str, message: str
) -> None:
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(sql)
    before = dump(db_path)
    with pytest.raises(RuntimeError, match=message):
        db_rollback_func(root_path_populated_with_config, blocks_back=2)
    assert dump(db_path) == before


def test_full_node_running(root_path_populated_with_config: Path, db_path: Path) -> None:
    before = dump(db_path)
    with Lockfile.create(service_launch_lock_path(root_path_populated_with_config, SERVICE_NAME)):
        with pytest.raises(RuntimeError, match="full node is running"):
            db_rollback_func(root_path_populated_with_config, blocks_back=1)
    assert dump(db_path) == before


def test_lock_held_during_rollback(
    root_path_populated_with_config: Path, db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rolled_back = False

    async def fake_rollback_db(db_path: Path, *, blocks_back: int) -> None:
        nonlocal rolled_back
        rolled_back = True
        with (
            pytest.raises(LockfileError),
            Lockfile.create(service_launch_lock_path(root_path_populated_with_config, SERVICE_NAME), timeout=0),
        ):
            pass

    monkeypatch.setattr(rollback_module, "rollback_db", fake_rollback_db)
    db_rollback_func(root_path_populated_with_config, blocks_back=1)
    assert rolled_back


@pytest.mark.parametrize(
    "args, stdin, exit_code, output, removed",
    [
        (["2", "--yes"], None, 0, "height: 17", 2),
        (["2"], "y\n", 0, "most recent 2 blocks", 2),
        (["2"], "n\n", 1, "Aborted", 0),
        (["--yes"], None, 1, "can't roll back 300 blocks, the peak height is 19", 0),
        (["0", "--yes"], None, 2, "Invalid value for '[BLOCKS_BACK]'", 0),
        (["2", "--yes", "--db", "missing.sqlite"], None, 1, "can't find missing.sqlite", 0),
    ],
)
def test_cli(
    root_path_populated_with_config: Path,
    db_path: Path,
    blocks: list[FullBlock],
    args: list[str],
    stdin: str | None,
    exit_code: int,
    output: str,
    removed: int,
) -> None:
    result = CliRunner().invoke(
        cli, ["--root-path", str(root_path_populated_with_config), "db", "rollback", *args], input=stdin
    )
    assert result.exit_code == exit_code, result.output
    if exit_code == 0:
        assert output in result.stdout
    else:
        assert output in result.stderr
    [(_, peak_hash)] = dump(db_path)["current_peak"]
    assert peak_hash == bytes32(blocks[-1 - removed].header_hash)


def test_cli_db_path(tmp_path: Path, db_path: Path, blocks: list[FullBlock]) -> None:
    copy_path = tmp_path / "copy.sqlite"
    with closing(sqlite3.connect(db_path)) as source, closing(sqlite3.connect(copy_path)) as destination:
        source.backup(destination)
    before = dump(db_path)

    result = CliRunner().invoke(
        cli, ["--root-path", str(tmp_path), "db", "rollback", "2", "--yes", "--db", str(copy_path)]
    )

    assert result.exit_code == 0, result.output
    assert "height: 17" in result.stdout
    [(_, peak_hash)] = dump(copy_path)["current_peak"]
    assert peak_hash == bytes32(blocks[-3].header_hash)
    assert dump(db_path) == before
