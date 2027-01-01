from __future__ import annotations

import dataclasses
import logging
import sqlite3
import time
from collections.abc import AsyncGenerator, Collection
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, ClassVar, cast

import typing_extensions
from aiosqlite import Connection, Cursor
from chia_rs import CoinRecord, CoinState, SpendBundleConditions, TransactionsInfo
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint32, uint64

from chia.consensus.coin_commitments import EMPTY_MERKLE_SET_ROOT, compute_coin_commitments_root
from chia.consensus.coin_store_protocol import CoinStoreProtocol, CoinStoreSnapshot
from chia.types.blockchain_format.coin import Coin
from chia.types.mempool_item import UnspentLineageInfo
from chia.util.batches import to_batches
from chia.util.db_wrapper import SQLITE_MAX_VARIABLE_NUMBER, DBWrapper2

if TYPE_CHECKING:
    from chia.full_node.block_store import BlockStore
    from chia.full_node.coin_store_warmer import CoinStoreWarmer

log = logging.getLogger(__name__)

_COIN_NAME_INDEX = "sqlite_autoindex_coin_record_1"
_PUZZLE_HASH_INDEX = "coin_puzzle_hash"
_FF_UNSPENT_INDEX = "coin_record_ph_ff_unspent_idx"
_PARENT_INDEX = "coin_parent_index"
_SPENT_INDEX = "coin_spent_index"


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
        rows = await conn.execute_fetchall("PRAGMA index_list('coin_record')")
        # index_list columns: seq, name, unique, origin, partial (1 = partial)
        partial = {row[1]: bool(row[4]) for row in rows}
        return cls(
            ff_unspent=_FF_UNSPENT_INDEX in partial,
            coin_parent=_PARENT_INDEX in partial,
            full_spent=partial.get(_SPENT_INDEX) is False,
        )


@typing_extensions.final
@dataclasses.dataclass
class _CoinStoreSnapshot:
    """
    A read view over the read transaction held open by `CoinStore.snapshot()`.
    Only obtainable through that context manager.
    """

    if TYPE_CHECKING:
        _protocol_check: ClassVar[CoinStoreSnapshot] = cast("_CoinStoreSnapshot", None)

    _coin_store: CoinStore
    _peak: tuple[uint32, bytes32] | None

    def peak(self) -> tuple[uint32, bytes32] | None:
        return self._peak

    async def get_coin_records(self, coin_ids: Collection[bytes32]) -> list[CoinRecord]:
        return await self._coin_store.get_coin_records(coin_ids)

    async def get_coins_added_at_height(self, height: uint32) -> list[CoinRecord]:
        return await self._coin_store.get_coins_added_at_height(height)

    async def get_coins_removed_at_height(self, height: uint32) -> list[CoinRecord]:
        return await self._coin_store.get_coins_removed_at_height(height)


@typing_extensions.final
@dataclasses.dataclass
class CoinStore:
    """
    This object handles CoinRecords in DB.
    """

    if TYPE_CHECKING:
        _protocol_check: ClassVar[CoinStoreProtocol] = cast("CoinStore", None)

    db_wrapper: DBWrapper2
    # Needed by snapshot() to read the peak. The peak physically lives in
    # BlockStore's tables for now; reading it over the snapshot's read
    # transaction (same database, same connection) keeps it consistent with
    # the coin reads. Moving the peak into the coin store is a later step.
    block_store: BlockStore | None = None
    # The indexes of this database's coin_record table
    layout: CoinIndexLayout | None = None
    # Reads ahead the pages new_block() writes, when warming is enabled
    _warmer: CoinStoreWarmer | None = None

    @property
    def _unspent_lineage_for_ph_idx(self) -> str:
        if self.layout is not None and self.layout.ff_unspent:
            return _FF_UNSPENT_INDEX
        return _PUZZLE_HASH_INDEX

    @property
    def _has_coin_parent_index(self) -> bool:
        return self.layout is not None and self.layout.coin_parent

    @classmethod
    async def ensure_schema(cls, db_wrapper: DBWrapper2) -> CoinIndexLayout:
        """Create the coin store tables and indexes if needed and read their layout"""
        if db_wrapper.db_version != 2:
            raise RuntimeError(f"CoinStore does not support database schema v{db_wrapper.db_version}")
        async with db_wrapper.writer_maybe_transaction() as conn:
            log.info("DB: Creating coin store tables and indexes.")
            # the coin_name is unique in this table because the CoinStore always
            # only represent a single peak
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS coin_record("
                "coin_name blob PRIMARY KEY,"
                " confirmed_index bigint,"
                " spent_index bigint,"  # if this is zero, it means the coin has not been spent
                " coinbase int,"
                " puzzle_hash blob,"
                " coin_parent blob,"
                " amount blob,"  # we use a blob of 8 bytes to store uint64
                " timestamp bigint)"
            )

            # Useful for reorg lookups
            log.info("DB: Creating index coin_confirmed_index")
            await conn.execute("CREATE INDEX IF NOT EXISTS coin_confirmed_index on coin_record(confirmed_index)")

            # Partial index: only spent coins (spent_index > 0). Unspent coins use
            # spent_index 0 or -1 and are never looked up by this index; height-0
            # removals are rejected in get_coins_removed_at_height. SQLite only
            # uses a partial index when the query WHERE implies the index
            # predicate, so lookups must include `spent_index>0` explicitly.
            # Existing DBs that already have a full coin_spent_index keep it
            # (CREATE IF NOT EXISTS); rebuilding would be too expensive.
            log.info("DB: Creating index coin_spent_index")
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS coin_spent_index on coin_record(spent_index) WHERE spent_index>0"
            )

            log.info("DB: Creating index coin_puzzle_hash")
            await conn.execute("CREATE INDEX IF NOT EXISTS coin_puzzle_hash on coin_record(puzzle_hash)")

            async with conn.execute("SELECT 1 FROM coin_record LIMIT 1") as cursor:
                is_new_db = await cursor.fetchone() is None
            if is_new_db:
                log.info("DB: Creating index coin_record_ph_ff_unspent_idx")
                # This partial index optimizes fast forward singleton latest
                # unspent queries. We're only adding it to new DBs to avoid
                # complex migrations that affect the huge coin records table.
                # The performance benefit outweighs the cost of this partial
                # index as it only includes rows where spent_index is -1.
                await conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS coin_record_ph_ff_unspent_idx
                        ON coin_record(puzzle_hash, spent_index)
                        WHERE spent_index = -1
                    """
                )
            layout = await CoinIndexLayout.read(conn)
        return layout

    @classmethod
    async def create(
        cls,
        db_wrapper: DBWrapper2,
        block_store: BlockStore | None = None,
        warmer: CoinStoreWarmer | None = None,
        *,
        layout: CoinIndexLayout | None = None,
    ) -> CoinStore:
        """
        If given a warmer, the store warms hinted blocks in the background and
        must be closed (see close()/managed()) before the warmer's connections
        and the db_wrapper close.
        """
        if db_wrapper.db_version != 2:
            raise RuntimeError(f"CoinStore does not support database schema v{db_wrapper.db_version}")
        if block_store is not None:
            # snapshot() consistency relies on both stores reading through
            # the same database wrapper (and thus the same read transaction)
            assert block_store.db_wrapper is db_wrapper
        self = CoinStore(db_wrapper, block_store)
        if layout is None:
            layout = await cls.ensure_schema(db_wrapper)
        self.layout = layout
        self._warmer = warmer
        if warmer is not None:
            log.info("coin store warming enabled: %s", layout)
        return self

    @classmethod
    @asynccontextmanager
    async def managed(
        cls,
        db_wrapper: DBWrapper2,
        block_store: BlockStore | None = None,
        warmer: CoinStoreWarmer | None = None,
        *,
        layout: CoinIndexLayout | None = None,
    ) -> AsyncGenerator[CoinStore, None]:
        """A store that's closed on exit. Exit before the warmer and the db_wrapper close"""
        self = await cls.create(db_wrapper, block_store, warmer, layout=layout)
        try:
            yield self
        finally:
            await self.close()

    async def close(self) -> None:
        """Stop warming and wait for in-flight warm queries. Later hints are ignored"""
        if self._warmer is not None:
            await self._warmer.close()

    def hint_new_block(self, conds: SpendBundleConditions | None, transactions_info: TransactionsInfo | None) -> None:
        """Starts warming the block's pages in the background. Never raises"""
        if conds is None or transactions_info is None or self._warmer is None:
            return
        try:
            key = (transactions_info.generator_root, transactions_info.generator_refs_root)
            self._warmer.warm(conds, key)
        except Exception:
            log.exception("coin store warm hint failed")

    async def num_unspent(self) -> int:
        async with self.db_wrapper.reader_no_transaction() as conn:
            async with conn.execute("SELECT COUNT(*) FROM coin_record WHERE spent_index <= 0") as cursor:
                row = await cursor.fetchone()
        if row is not None:
            count: int = row[0]
            return count
        return 0

    async def new_block(
        self,
        height: uint32,
        timestamp: uint64,
        included_reward_coins: Collection[Coin],
        tx_additions: Collection[tuple[bytes32, Coin, bool]],
        tx_removals: list[bytes32],
    ) -> None:
        """
        Only called for blocks which are blocks (and thus have rewards and transactions)
        """

        if self._warmer is not None:
            self._warmer.note_new_block(height, tx_removals)

        start = time.monotonic()

        db_values_to_insert = []

        for coin_id, coin, same_as_parent in tx_additions:
            db_values_to_insert.append(
                (
                    coin_id,
                    # confirmed_index
                    height,
                    # spent_index
                    -1 if same_as_parent else 0,
                    # coinbase
                    0,
                    coin.puzzle_hash,
                    coin.parent_coin_info,
                    coin.amount.stream_to_bytes(),
                    timestamp,
                )
            )

        if height == 0:
            assert len(included_reward_coins) == 0
        else:
            assert len(included_reward_coins) >= 2

        for coin in included_reward_coins:
            db_values_to_insert.append(
                (
                    coin.name(),
                    # confirmed_index
                    height,
                    # spent_index
                    0,
                    # coinbase
                    1,
                    coin.puzzle_hash,
                    coin.parent_coin_info,
                    coin.amount.stream_to_bytes(),
                    timestamp,
                )
            )

        async with self.db_wrapper.writer_maybe_transaction() as conn:
            await conn.executemany("INSERT INTO coin_record VALUES(?, ?, ?, ?, ?, ?, ?, ?)", db_values_to_insert)
        await self._set_spent(tx_removals, height)

        end = time.monotonic()
        took_too_long = end - start > 10

        message = (
            f"Height {height}: It took {end - start:0.2f}s to apply {len(tx_additions)} additions and "
            + f"{len(tx_removals)} removals to the coin store."
        )

        if took_too_long:
            level = logging.WARNING
            message += " Make sure blockchain database is on a fast drive"
        else:
            level = logging.DEBUG

        log.log(level, message)

    # Checks DB and DiffStores for CoinRecord with coin_name and returns it
    async def get_coin_record(self, coin_name: bytes32) -> CoinRecord | None:
        async with self.db_wrapper.reader_no_transaction() as conn:
            async with conn.execute(
                "SELECT confirmed_index, spent_index, coinbase, puzzle_hash, "
                "coin_parent, amount, timestamp FROM coin_record WHERE coin_name=?",
                (coin_name,),
            ) as cursor:
                row = await cursor.fetchone()
                if row is not None:
                    coin = self.row_to_coin(row)
                    spent_index = uint32(0) if row[1] <= 0 else uint32(row[1])
                    return CoinRecord(coin, row[0], spent_index, row[2] != 0, row[6])
        return None

    async def get_coin_records(self, coin_ids: Collection[bytes32]) -> list[CoinRecord]:
        if len(coin_ids) == 0:
            return []

        coins: list[CoinRecord] = []

        async with self.db_wrapper.reader_no_transaction() as conn:
            cursors: list[Cursor] = []
            for batch in to_batches(coin_ids, SQLITE_MAX_VARIABLE_NUMBER):
                names_db: tuple[Any, ...] = tuple(batch.entries)
                cursors.append(
                    await conn.execute(
                        f"SELECT confirmed_index, spent_index, coinbase, puzzle_hash, "
                        f"coin_parent, amount, timestamp FROM coin_record "
                        f"WHERE coin_name in ({','.join(['?'] * len(names_db))}) ",
                        names_db,
                    )
                )

            for cursor in cursors:
                for row in await cursor.fetchall():
                    coin = self.row_to_coin(row)
                    spent_index = uint32(0) if row[1] <= 0 else uint32(row[1])
                    record = CoinRecord(coin, row[0], spent_index, row[2] != 0, row[6])
                    coins.append(record)

        return coins

    async def get_coins_added_at_height(self, height: uint32) -> list[CoinRecord]:
        async with self.db_wrapper.reader_no_transaction() as conn:
            async with conn.execute(
                "SELECT confirmed_index, spent_index, coinbase, puzzle_hash, "
                "coin_parent, amount, timestamp FROM coin_record WHERE confirmed_index=?",
                (height,),
            ) as cursor:
                rows = await cursor.fetchall()
                coins = []
                for row in rows:
                    coin = self.row_to_coin(row)
                    spent_index = uint32(0) if row[1] <= 0 else uint32(row[1])
                    coins.append(CoinRecord(coin, row[0], spent_index, row[2] != 0, row[6]))
                return coins

    async def get_coins_removed_at_height(self, height: uint32) -> list[CoinRecord]:
        # Special case to avoid querying all unspent coins (spent_index=0)
        if height == 0:
            return []
        async with self.db_wrapper.reader_no_transaction() as conn:
            async with conn.execute(
                # `spent_index>0` is required for SQLite to use the partial coin_spent_index.
                "SELECT confirmed_index, spent_index, coinbase, puzzle_hash, "
                "coin_parent, amount, timestamp FROM coin_record "
                "WHERE spent_index=? AND spent_index>0",
                (height,),
            ) as cursor:
                coins = []
                for row in await cursor.fetchall():
                    if row[1] > 0:
                        coin = self.row_to_coin(row)
                        coin_record = CoinRecord(coin, row[0], row[1], row[2] != 0, row[6])
                        coins.append(coin_record)
                return coins

    @asynccontextmanager
    async def snapshot(self) -> AsyncGenerator[_CoinStoreSnapshot, None]:
        """
        Acquire a consistent read view of the coin store.

        This holds a read transaction open for the duration of the scope, so
        all reads made through the snapshot observe the same database state:
        writes committed after acquisition become visible only after the
        scope exits. The peak is read inside the same transaction (which also
        pins the sqlite snapshot) and cached, so `peak()` is consistent with
        the coin reads by construction.

        Reads must be made from the task that acquired the snapshot: the
        underlying read connection is associated with the current asyncio
        task, and reads from other tasks would use a different connection
        outside this transaction.
        """
        if self.block_store is None:
            raise RuntimeError("CoinStore.snapshot() requires a block_store reference to read the peak")
        async with self.db_wrapper.reader():
            peak: tuple[uint32, bytes32] | None = None
            peak_row = await self.block_store.get_peak()
            if peak_row is not None:
                peak = (peak_row[1], peak_row[0])
            yield _CoinStoreSnapshot(self, peak)

    async def get_coin_commitments_root(self, height: uint32) -> bytes32:
        # spent_index is 0 for unspent coins, so height 0 can't be queried; it has no spends
        if height == 0:
            return EMPTY_MERKLE_SET_ROOT

        # one reader snapshot, so a concurrent peak change can't mix coin states between the two queries
        async with self.db_wrapper.reader() as conn:
            async with conn.execute(
                # `spent_index>0` is required for SQLite to use the partial coin_spent_index.
                "SELECT coin_name FROM coin_record INDEXED BY coin_spent_index WHERE spent_index=? AND spent_index>0",
                (height,),
            ) as cursor:
                spent_coin_ids = [bytes32(row[0]) for row in await cursor.fetchall()]

            async with conn.execute(
                # coinbase=0 excludes reward coins
                "SELECT puzzle_hash, coin_parent, amount FROM coin_record INDEXED BY coin_confirmed_index "
                "WHERE confirmed_index=? AND coinbase=0",
                (height,),
            ) as cursor:
                created_coins = [
                    Coin(bytes32(row[1]), bytes32(row[0]), uint64.from_bytes(row[2])) for row in await cursor.fetchall()
                ]

        return compute_coin_commitments_root(spent_coin_ids, created_coins)

    # Checks DB and DiffStores for CoinRecords with puzzle_hash and returns them
    async def get_coin_records_by_puzzle_hash(
        self,
        include_spent_coins: bool,
        puzzle_hash: bytes32,
        start_height: uint32 = uint32(0),
        end_height: uint32 = uint32((2**32) - 1),
    ) -> list[CoinRecord]:
        coins = set()

        async with self.db_wrapper.reader_no_transaction() as conn:
            async with conn.execute(
                f"SELECT confirmed_index, spent_index, coinbase, puzzle_hash, "
                f"coin_parent, amount, timestamp FROM coin_record INDEXED BY coin_puzzle_hash WHERE puzzle_hash=? "
                f"AND confirmed_index>=? AND confirmed_index<? "
                f"{'' if include_spent_coins else 'AND spent_index <= 0'}",
                (puzzle_hash, start_height, end_height),
            ) as cursor:
                for row in await cursor.fetchall():
                    coin = self.row_to_coin(row)
                    spent_index = uint32(0) if row[1] <= 0 else uint32(row[1])
                    coins.add(CoinRecord(coin, row[0], spent_index, row[2] != 0, row[6]))
                return list(coins)

    async def get_coin_records_by_puzzle_hashes(
        self,
        include_spent_coins: bool,
        puzzle_hashes: list[bytes32],
        start_height: uint32 = uint32(0),
        end_height: uint32 = uint32((2**32) - 1),
    ) -> list[CoinRecord]:
        if len(puzzle_hashes) == 0:
            return []

        coins = set()
        puzzle_hashes_db: tuple[Any, ...]
        puzzle_hashes_db = tuple(puzzle_hashes)

        async with self.db_wrapper.reader_no_transaction() as conn:
            async with conn.execute(
                f"SELECT confirmed_index, spent_index, coinbase, puzzle_hash, "
                f"coin_parent, amount, timestamp FROM coin_record INDEXED BY coin_puzzle_hash "
                f"WHERE puzzle_hash in ({'?,' * (len(puzzle_hashes) - 1)}?) "
                f"AND confirmed_index>=? AND confirmed_index<? "
                f"{'' if include_spent_coins else 'AND spent_index <= 0'}",
                (*puzzle_hashes_db, start_height, end_height),
            ) as cursor:
                for row in await cursor.fetchall():
                    coin = self.row_to_coin(row)
                    spent_index = uint32(0) if row[1] <= 0 else uint32(row[1])
                    coins.add(CoinRecord(coin, row[0], spent_index, row[2] != 0, row[6]))
                return list(coins)

    async def get_coin_records_by_names(
        self,
        include_spent_coins: bool,
        names: list[bytes32],
        start_height: uint32 = uint32(0),
        end_height: uint32 = uint32((2**32) - 1),
    ) -> list[CoinRecord]:
        if len(names) == 0:
            return []

        coins = set()

        async with self.db_wrapper.reader_no_transaction() as conn:
            async with conn.execute(
                f"SELECT confirmed_index, spent_index, coinbase, puzzle_hash, "
                f"coin_parent, amount, timestamp FROM coin_record INDEXED BY sqlite_autoindex_coin_record_1 "
                f"WHERE coin_name in ({'?,' * (len(names) - 1)}?) "
                f"AND confirmed_index>=? AND confirmed_index<? "
                f"{'' if include_spent_coins else 'AND spent_index <= 0'}",
                [*names, start_height, end_height],
            ) as cursor:
                for row in await cursor.fetchall():
                    coin = self.row_to_coin(row)
                    spent_index = uint32(0) if row[1] <= 0 else uint32(row[1])
                    coins.add(CoinRecord(coin, row[0], spent_index, row[2] != 0, row[6]))

        return list(coins)

    def row_to_coin(self, row: sqlite3.Row) -> Coin:
        return Coin(bytes32(row[4]), bytes32(row[3]), uint64.from_bytes(row[5]))

    def row_to_coin_state(self, row: sqlite3.Row) -> CoinState:
        coin = self.row_to_coin(row)
        spent_h = None
        if row[1] > 0:
            spent_h = row[1]
        return CoinState(coin, spent_h, row[0])

    async def get_coin_states_by_puzzle_hashes(
        self,
        include_spent_coins: bool,
        puzzle_hashes: set[bytes32],
        min_height: uint32 = uint32(0),
        *,
        max_items: int = 50000,
    ) -> set[CoinState]:
        if len(puzzle_hashes) == 0:
            return set()

        coins: set[CoinState] = set()
        async with self.db_wrapper.reader_no_transaction() as conn:
            for batch in to_batches(puzzle_hashes, SQLITE_MAX_VARIABLE_NUMBER):
                puzzle_hashes_db: tuple[Any, ...] = tuple(batch.entries)
                async with conn.execute(
                    f"SELECT confirmed_index, spent_index, coinbase, puzzle_hash, "
                    f"coin_parent, amount, timestamp FROM coin_record INDEXED BY coin_puzzle_hash "
                    f"WHERE puzzle_hash in ({'?,' * (len(batch.entries) - 1)}?) "
                    f"AND (confirmed_index>=? OR spent_index>=?)"
                    f"{'' if include_spent_coins else ' AND spent_index <= 0'}"
                    " LIMIT ?",
                    (*puzzle_hashes_db, min_height, min_height, max_items - len(coins)),
                ) as cursor:
                    row: sqlite3.Row
                    for row in await cursor.fetchall():
                        coins.add(self.row_to_coin_state(row))

                if len(coins) >= max_items:
                    break

        return coins

    async def get_coin_records_by_parent_ids(
        self,
        include_spent_coins: bool,
        parent_ids: list[bytes32],
        start_height: uint32 = uint32(0),
        end_height: uint32 = uint32((2**32) - 1),
        *,
        max_items: int = 50000,
    ) -> list[CoinRecord]:
        if len(parent_ids) == 0:
            return []

        coins: set[CoinRecord] = set()
        async with self.db_wrapper.reader_no_transaction() as conn:
            for batch in to_batches(parent_ids, SQLITE_MAX_VARIABLE_NUMBER - 3):
                parent_ids_db = tuple(batch.entries)
                parent_ids_placeholders = ",".join("?" * len(parent_ids_db))
                if self._has_coin_parent_index:
                    query = f"""
                        SELECT
                            confirmed_index, spent_index, coinbase,
                            puzzle_hash, coin_parent, amount, timestamp
                        FROM coin_record INDEXED BY coin_parent_index
                        WHERE
                            coin_parent IN ({parent_ids_placeholders})
                            AND confirmed_index >= ? AND confirmed_index < ?
                            {"" if include_spent_coins else "AND spent_index <= 0"}
                        LIMIT ?
                    """
                else:
                    query = f"""
                        SELECT
                            child.confirmed_index, child.spent_index,
                            child.coinbase, child.puzzle_hash,
                            child.coin_parent, child.amount, child.timestamp
                        FROM coin_record AS parent INDEXED BY sqlite_autoindex_coin_record_1
                        JOIN coin_record AS child INDEXED BY coin_confirmed_index
                            ON child.confirmed_index = parent.spent_index
                            AND child.coin_parent = parent.coin_name
                        WHERE
                            parent.coin_name IN ({parent_ids_placeholders})
                            AND parent.spent_index > 0
                            AND parent.spent_index >= ?
                            AND parent.spent_index < ?
                            {"" if include_spent_coins else "AND child.spent_index <= 0"}
                        LIMIT ?
                    """
                async with conn.execute(
                    query, (*parent_ids_db, start_height, end_height, max_items - len(coins))
                ) as cursor:
                    async for row in cursor:
                        coin = self.row_to_coin(row)
                        spent_index = uint32(0) if row[1] <= 0 else uint32(row[1])
                        coins.add(CoinRecord(coin, row[0], spent_index, row[2] != 0, row[6]))
                if len(coins) >= max_items:
                    break

        return list(coins)

    async def get_coin_states_by_ids(
        self,
        include_spent_coins: bool,
        coin_ids: Collection[bytes32],
        min_height: uint32 = uint32(0),
        *,
        max_height: uint32 = uint32.MAXIMUM,
        max_items: int = 50000,
    ) -> list[CoinState]:
        if len(coin_ids) == 0:
            return []

        coins: list[CoinState] = []
        async with self.db_wrapper.reader_no_transaction() as conn:
            for batch in to_batches(coin_ids, SQLITE_MAX_VARIABLE_NUMBER):
                coin_ids_db: tuple[Any, ...] = tuple(batch.entries)

                max_height_sql = ""
                if max_height != uint32.MAXIMUM:
                    max_height_sql = f"AND confirmed_index<={max_height} AND spent_index<={max_height}"

                async with conn.execute(
                    f"SELECT confirmed_index, spent_index, coinbase, puzzle_hash, coin_parent, amount, timestamp "
                    f"FROM coin_record WHERE coin_name in ({'?,' * (len(batch.entries) - 1)}?) "
                    f"AND (confirmed_index>=? OR spent_index>=?) {max_height_sql}"
                    f"{'' if include_spent_coins else 'AND spent_index <= 0'}"
                    " LIMIT ?",
                    (*coin_ids_db, min_height, min_height, max_items - len(coins)),
                ) as cursor:
                    for row in await cursor.fetchall():
                        coins.append(self.row_to_coin_state(row))
                if len(coins) >= max_items:
                    break

        return coins

    MAX_PUZZLE_HASH_BATCH_SIZE: ClassVar[int] = SQLITE_MAX_VARIABLE_NUMBER - 10

    async def batch_coin_states_by_puzzle_hashes(
        self,
        puzzle_hashes: list[bytes32],
        *,
        min_height: uint32 = uint32(0),
        include_spent: bool = True,
        include_unspent: bool = True,
        include_hinted: bool = True,
        min_amount: uint64 = uint64(0),
        max_items: int = 50000,
    ) -> tuple[list[CoinState], uint32 | None]:
        """
        Returns the coin states, as well as the next block height (or `None` if finished).
        You cannot exceed `CoinStore.MAX_PUZZLE_HASH_BATCH_SIZE` puzzle hashes in the query.
        """

        # This should be able to be changed later without breaking the protocol.
        # We have a small deduction for other variables to be added to the query.
        assert len(puzzle_hashes) <= CoinStore.MAX_PUZZLE_HASH_BATCH_SIZE

        if len(puzzle_hashes) == 0:
            return [], None

        # Coin states are keyed by coin id to filter out and prevent duplicates.
        coin_states_dict: dict[bytes32, CoinState] = dict()
        coin_states: list[CoinState]

        async with self.db_wrapper.reader() as conn:
            puzzle_hashes_db = tuple(puzzle_hashes)
            puzzle_hash_count = len(puzzle_hashes_db)

            require_spent = "spent_index>0"
            require_unspent = "spent_index <= 0"
            amount_filter = "AND amount>=? " if min_amount > 0 else ""

            if include_spent and include_unspent:
                height_filter = ""
            elif include_spent:
                height_filter = f"AND {require_spent}"
            elif include_unspent:
                height_filter = f"AND {require_unspent}"
            else:
                # There are no coins which are both spent and unspent, so we're finished.
                return [], None

            cursor = await conn.execute(
                f"SELECT confirmed_index, spent_index, coinbase, puzzle_hash, "
                f"coin_parent, amount, timestamp FROM coin_record INDEXED BY coin_puzzle_hash "
                f"WHERE puzzle_hash in ({'?,' * (puzzle_hash_count - 1)}?) "
                f"AND (confirmed_index>=? OR spent_index>=?) "
                f"{height_filter} {amount_filter}"
                f"ORDER BY MAX(confirmed_index, spent_index) ASC "
                f"LIMIT ?",
                (
                    puzzle_hashes_db
                    + (min_height, min_height)
                    + ((min_amount.to_bytes(8, "big"),) if min_amount > 0 else ())
                    + (max_items + 1,)
                ),
            )

            for row in await cursor.fetchall():
                coin_state = self.row_to_coin_state(row)
                coin_states_dict[coin_state.coin.name()] = coin_state

            if include_hinted:
                cursor = await conn.execute(
                    f"SELECT confirmed_index, spent_index, coinbase, puzzle_hash, "
                    f"coin_parent, amount, timestamp FROM coin_record INDEXED BY sqlite_autoindex_coin_record_1 "
                    f"WHERE coin_name IN (SELECT coin_id FROM hints "
                    f"WHERE hint IN ({'?,' * (puzzle_hash_count - 1)}?)) "
                    f"AND (confirmed_index>=? OR spent_index>=?) "
                    f"{height_filter} {amount_filter}"
                    f"ORDER BY MAX(confirmed_index, spent_index) ASC "
                    f"LIMIT ?",
                    (
                        puzzle_hashes_db
                        + (min_height, min_height)
                        + ((min_amount.to_bytes(8, "big"),) if min_amount > 0 else ())
                        + (max_items + 1,)
                    ),
                )

                for row in await cursor.fetchall():
                    coin_state = self.row_to_coin_state(row)
                    coin_states_dict[coin_state.coin.name()] = coin_state

            coin_states = list(coin_states_dict.values())

            if include_hinted:
                coin_states.sort(key=lambda cr: max(cr.created_height or uint32(0), cr.spent_height or uint32(0)))
                while len(coin_states) > max_items + 1:
                    coin_states.pop()

        # If there aren't too many coin states, we've finished syncing these hashes.
        # There is no next height to start from, so return `None`.
        if len(coin_states) <= max_items:
            return coin_states, None

        # The last item is the start of the next batch of coin states.
        next_coin_state = coin_states.pop()
        next_height = uint32(max(next_coin_state.created_height or 0, next_coin_state.spent_height or 0))

        # In order to prevent blocks from being split up between batches, remove
        # all coin states whose max height is the same as the last coin state's height.
        while len(coin_states) > 0:
            last_coin_state = coin_states[-1]
            height = uint32(max(last_coin_state.created_height or 0, last_coin_state.spent_height or 0))
            if height != next_height:
                break

            coin_states.pop()

        return coin_states, next_height

    async def rollback_to_block(self, block_index: int) -> dict[bytes32, CoinRecord]:
        """
        Note that block_index can be negative, in which case everything is rolled back
        Returns a map of coin ID to coin record for modified items.
        """

        coin_changes: dict[bytes32, CoinRecord] = {}
        # Add coins that are confirmed in the reverted blocks to the list of updated coins.
        async with self.db_wrapper.writer_maybe_transaction() as conn:
            rows = await conn.execute_fetchall(
                "SELECT confirmed_index, spent_index, coinbase, puzzle_hash, "
                "coin_parent, amount, timestamp, coin_name FROM coin_record WHERE confirmed_index>?",
                (block_index,),
            )
            for row in rows:
                coin = self.row_to_coin(row)
                spent_index = uint32(0) if row[1] <= 0 else uint32(row[1])
                record = CoinRecord(coin, uint32(0), spent_index, row[2] != 0, uint64(0))
                coin_name = bytes32(row[7])
                coin_changes[coin_name] = record

            # Delete reverted blocks from storage
            await conn.execute("DELETE FROM coin_record WHERE confirmed_index>?", (block_index,))

            # Add coins that are confirmed in the reverted blocks to the list of changed coins.
            # `spent_index>0` is required for SQLite to use the partial coin_spent_index
            # (and correctly excludes unspent sentinels 0 / -1 for negative block_index).
            rows = await conn.execute_fetchall(
                "SELECT confirmed_index, spent_index, coinbase, puzzle_hash, "
                "coin_parent, amount, timestamp, coin_name FROM coin_record "
                "WHERE spent_index>? AND spent_index>0",
                (block_index,),
            )
            for row in rows:
                coin = self.row_to_coin(row)
                record = CoinRecord(coin, row[0], uint32(0), row[2] != 0, row[6])
                coin_name = bytes32(row[7])
                if coin_name not in coin_changes:
                    coin_changes[coin_name] = record

            # If the coin to update is not a reward coin and its parent is
            # spent and has the same puzzle hash and amount, we set its
            # spent_index to -1 as a potential fast forward singleton unspent
            # otherwise we set it to 0 as a normal unspent.
            await conn.execute(
                """
                UPDATE coin_record INDEXED BY coin_spent_index
                SET spent_index = CASE
                    WHEN
                        coinbase = 0 AND
                        EXISTS (
                            SELECT 1
                            FROM coin_record AS parent INDEXED BY sqlite_autoindex_coin_record_1
                            WHERE
                                parent.coin_name = coin_record.coin_parent AND
                                parent.puzzle_hash = coin_record.puzzle_hash AND
                                parent.amount = coin_record.amount AND
                                parent.spent_index > 0
                        )
                    THEN -1
                    ELSE 0
                END
                WHERE spent_index > ? AND spent_index > 0
                """,
                (block_index,),
            )
        return coin_changes

    # Update coin_record to be spent in DB
    async def _set_spent(self, coin_names: list[bytes32], index: uint32) -> None:
        assert len(coin_names) == 0 or index > 0

        if len(coin_names) == 0:
            return None

        async with self.db_wrapper.writer_maybe_transaction() as conn:
            rows_updated: int = 0
            for batch in to_batches(coin_names, SQLITE_MAX_VARIABLE_NUMBER):
                name_params = ",".join(["?"] * len(batch.entries))
                ret: Cursor = await conn.execute(
                    f"UPDATE coin_record INDEXED BY sqlite_autoindex_coin_record_1 "
                    f"SET spent_index={index} "
                    f"WHERE spent_index <= 0 "
                    f"AND coin_name IN ({name_params})",
                    batch.entries,
                )
                rows_updated += ret.rowcount
            if rows_updated != len(coin_names):
                raise ValueError(
                    f"Invalid operation to set spent, total updates {rows_updated} expected {len(coin_names)}"
                )

    # Lookup the most recent unspent lineage that matches a puzzle hash
    async def get_unspent_lineage_info_for_puzzle_hash(self, puzzle_hash: bytes32) -> UnspentLineageInfo | None:
        async with self.db_wrapper.reader_no_transaction() as conn:
            async with conn.execute(
                "SELECT unspent.coin_name, "
                "unspent.coin_parent, "
                "parent.coin_parent "
                "FROM coin_record AS unspent "
                f"INDEXED BY {self._unspent_lineage_for_ph_idx} "
                "LEFT JOIN coin_record AS parent ON unspent.coin_parent = parent.coin_name "
                "WHERE unspent.spent_index = -1 "
                "AND parent.spent_index > 0 "
                "AND unspent.puzzle_hash = ? "
                "AND parent.puzzle_hash = unspent.puzzle_hash "
                "AND parent.amount = unspent.amount",
                (puzzle_hash,),
            ) as cursor:
                rows = list(await cursor.fetchall())
                if len(rows) != 1:
                    log.debug("Expected 1 unspent with puzzle hash %s, but found %s", puzzle_hash.hex(), len(rows))
                    return None
                coin_id, parent_id, parent_parent_id = rows[0]
                return UnspentLineageInfo(
                    coin_id=bytes32(coin_id), parent_id=bytes32(parent_id), parent_parent_id=bytes32(parent_parent_id)
                )

    async def is_empty(self) -> bool:
        """
        Returns True if the coin store is empty, False otherwise.
        """
        async with self.db_wrapper.reader_no_transaction() as conn:
            async with conn.execute("SELECT coin_name FROM coin_record LIMIT 1") as cursor:
                row = await cursor.fetchone()
                return row is None or len(row) == 0
