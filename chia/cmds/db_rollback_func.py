from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any

from chia.full_node.block_store import BlockStore
from chia.full_node.coin_store import CoinStore
from chia.full_node.hint_store import HintStore
from chia.util.config import load_config
from chia.util.db_version import lookup_db_version
from chia.util.db_wrapper import DBWrapper2, manage_connection
from chia.util.lock import Lockfile, LockfileError, service_launch_lock_path
from chia.util.path import path_from_root

# CoinStore.rollback_to_block() returns every coin it touched, so roll back in
# steps to bound memory use (and to have something to report progress on)
BLOCKS_PER_STEP = 1000


def db_rollback_func(root_path: Path, in_db_path: Path | None = None, *, blocks_back: int) -> None:
    if in_db_path is None:
        config: dict[str, Any] = load_config(root_path, "config.yaml")["full_node"]
        db_path_replaced: str = config["database_path"].replace("CHALLENGE", config["selected_network"])
        in_db_path = path_from_root(root_path, db_path_replaced)

    # sqlite would otherwise create an empty database
    if not in_db_path.is_file():
        raise RuntimeError(f"can't find {in_db_path}")

    try:
        # the same lock a running full node holds, see Service.run()
        with Lockfile.create(service_launch_lock_path(root_path, "full_node"), timeout=1):
            asyncio.run(rollback_db(in_db_path, blocks_back=blocks_back))
    except LockfileError as e:
        raise RuntimeError("the full node is running, stop it first with: chia stop node") from e
    except sqlite3.Error as e:
        raise RuntimeError(f"{e}. No blocks were removed") from e


async def rollback_db(db_path: Path, *, blocks_back: int) -> None:
    async with manage_connection(db_path, name="version_check") as conn:
        db_version = await lookup_db_version(conn)
    if db_version != 2:
        raise RuntimeError(f"BlockStore does not support database schema v{db_version}")

    async with DBWrapper2.managed(db_path, db_version=db_version, reader_count=1) as db_wrapper:
        # everything below happens in a single transaction. Any failure, or
        # interruption, leaves the database as it was
        async with db_wrapper.writer() as conn:
            block_store = await BlockStore.create(db_wrapper, use_cache=False)
            coin_store = await CoinStore.create(db_wrapper)
            await HintStore.create(coin_store)

            peak = await block_store.get_peak()
            if peak is None:
                raise RuntimeError("Database is missing the peak block")
            peak_height = peak[1]
            target_height = peak_height - blocks_back
            if target_height < 0:
                raise RuntimeError(f"can't roll back {blocks_back} blocks, the peak height is {peak_height}")
            target = await block_store.get_block_records_in_range(target_height, target_height)
            if len(target) != 1:
                raise RuntimeError(f"expected 1 main chain block at height {target_height}, found {len(target)}")
            [target_hash] = target

            width = len(str(peak_height))
            print(f"rolling back from height {peak_height} to {target_height}")
            for height in (*range(peak_height - BLOCKS_PER_STEP, target_height, -BLOCKS_PER_STEP), target_height):
                await conn.execute(
                    "DELETE FROM hints WHERE coin_id IN (SELECT coin_name FROM coin_record WHERE confirmed_index>?)",
                    (height,),
                )
                await coin_store.rollback_to_block(height)
                await conn.execute(
                    "DELETE FROM sub_epoch_segments_v3 WHERE ses_block_hash IN "
                    "(SELECT header_hash FROM full_blocks WHERE height>?)",
                    (height,),
                )
                # BlockStore.rollback() keeps the blocks, as orphans. Remove them, along with existing orphans, to
                # have the node download and validate them again
                await conn.execute("DELETE FROM full_blocks WHERE height>?", (height,))
                print(f"\r{height:<{width}}", end="", flush=True)
            await block_store.set_peak(target_hash)
        print(f"\nnew peak: {target_hash.hex()} height: {target_height}")
