from __future__ import annotations

import logging

import pytest
from chia_rs import CoinRecord
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint32, uint64

from chia._tests.core.full_node.test_full_node import find_reward_coin
from chia._tests.util.coin_store import add_coin_records_to_db
from chia._tests.util.db_connection import DBConnection
from chia.full_node.coin_store import CoinStore
from chia.full_node.hint_store import HintStore
from chia.server.server import ChiaServer
from chia.simulator.block_tools import BlockTools
from chia.simulator.full_node_simulator import FullNodeSimulator
from chia.simulator.wallet_tools import WalletTool
from chia.types.blockchain_format.coin import Coin
from chia.types.condition_opcodes import ConditionOpcode
from chia.types.condition_with_args import ConditionWithArgs
from chia.types.mempool_item import UnspentLineageInfo
from chia.util.casts import int_to_bytes
from chia.util.hash import std_hash

log = logging.getLogger(__name__)


@pytest.mark.anyio
async def test_basic_store(db_version: int) -> None:
    async with DBConnection(db_version) as db_wrapper:
        hint_store = await HintStore.create(await CoinStore.create(db_wrapper))
        hint_0 = 32 * b"\0"
        hint_1 = 32 * b"\1"
        not_existing_hint = 32 * b"\3"

        coin_id_0 = bytes32(32 * b"\4")
        coin_id_1 = bytes32(32 * b"\5")
        coin_id_2 = bytes32(32 * b"\6")

        hints = [(coin_id_0, hint_0), (coin_id_1, hint_0), (coin_id_2, hint_1)]
        await hint_store.add_hints(hints)
        coins_for_hint_0 = await hint_store.get_coin_ids(hint_0)

        assert coin_id_0 in coins_for_hint_0
        assert coin_id_1 in coins_for_hint_0

        coins_for_hint_1 = await hint_store.get_coin_ids(hint_1)
        assert coin_id_2 in coins_for_hint_1

        coins_for_non_hint = await hint_store.get_coin_ids(not_existing_hint)
        assert coins_for_non_hint == []


@pytest.mark.anyio
async def test_duplicate_coins(db_version: int) -> None:
    async with DBConnection(db_version) as db_wrapper:
        hint_store = await HintStore.create(await CoinStore.create(db_wrapper))
        hint_0 = 32 * b"\0"
        hint_1 = 32 * b"\1"

        coin_id_0 = bytes32(32 * b"\4")

        hints = [(coin_id_0, hint_0), (coin_id_0, hint_1)]
        await hint_store.add_hints(hints)
        coins_for_hint_0 = await hint_store.get_coin_ids(hint_0)
        assert coin_id_0 in coins_for_hint_0

        coins_for_hint_1 = await hint_store.get_coin_ids(hint_1)
        assert coin_id_0 in coins_for_hint_1


@pytest.mark.anyio
async def test_duplicate_hints(db_version: int) -> None:
    async with DBConnection(db_version) as db_wrapper:
        hint_store = await HintStore.create(await CoinStore.create(db_wrapper))
        hint_0 = 32 * b"\0"
        hint_1 = 32 * b"\1"

        coin_id_0 = bytes32(32 * b"\4")
        coin_id_1 = bytes32(32 * b"\5")

        hints = [(coin_id_0, hint_0), (coin_id_1, hint_0)]
        await hint_store.add_hints(hints)
        coins_for_hint_0 = await hint_store.get_coin_ids(hint_0)
        assert coin_id_0 in coins_for_hint_0
        assert coin_id_1 in coins_for_hint_0

        coins_for_hint_1 = await hint_store.get_coin_ids(hint_1)
        assert coins_for_hint_1 == []


@pytest.mark.anyio
async def test_duplicates(db_version: int) -> None:
    async with DBConnection(db_version) as db_wrapper:
        hint_store = await HintStore.create(await CoinStore.create(db_wrapper))
        hint_0 = 32 * b"\0"
        coin_id_0 = bytes32(32 * b"\4")

        for i in range(2):
            hints = [(coin_id_0, hint_0), (coin_id_0, hint_0)]
            await hint_store.add_hints(hints)
        coins_for_hint_0 = await hint_store.get_coin_ids(hint_0)
        assert coin_id_0 in coins_for_hint_0

        async with db_wrapper.reader_no_transaction() as conn:
            cursor = await conn.execute("SELECT COUNT(*) FROM hints")
            rows = list(await cursor.fetchall())

        # even though we inserted the pair multiple times, there's only one
        # entry in the DB
        assert rows[0][0] == 1


@pytest.mark.anyio
async def test_coin_ids_multi(db_version: int) -> None:
    async with DBConnection(db_version) as db_wrapper:
        hint_store = await HintStore.create(await CoinStore.create(db_wrapper))
        hints = [32 * i.to_bytes(1, byteorder="big", signed=False) for i in range(256)]
        coin_ids = [bytes32(32 * i.to_bytes(1, byteorder="big", signed=False)) for i in range(256)]

        expected: dict[bytes, list[bytes32]] = {}
        expected[hints[0]] = coin_ids[0:10]
        expected[hints[1]] = coin_ids[10:15]
        expected[hints[2]] = [coin_ids[15]]
        expected[hints[3]] = [coin_ids[16]]
        expected[hints[4]] = coin_ids[17:20]

        items = [(coin_id, hint) for hint, coin_ids in expected.items() for coin_id in coin_ids]

        await hint_store.add_hints(items)

        # Try all at once
        actual = await hint_store.get_coin_ids_multi(set(expected.keys()))

        assert set(actual) == {coin_id for coin_ids in expected.values() for coin_id in coin_ids}

        # Try empty set
        assert await hint_store.get_coin_ids_multi(set()) == []

        # Try one at a time
        for hint, coin_ids in expected.items():
            actual = await hint_store.get_coin_ids_multi({hint})
            assert set(actual) == set(coin_ids)


@pytest.mark.anyio
async def test_hints_in_blockchain(
    wallet_nodes: tuple[
        FullNodeSimulator, FullNodeSimulator, ChiaServer, ChiaServer, WalletTool, WalletTool, BlockTools
    ],
) -> None:
    full_node_1, _full_node_2, _server_1, _server_2, _wallet_a, _wallet_receiver, bt = wallet_nodes

    blocks = bt.get_consecutive_blocks(
        5,
        block_list_input=[],
        guarantee_transaction_block=True,
        farmer_reward_puzzle_hash=bt.pool_ph,
    )
    for block in blocks:
        await full_node_1.full_node.add_block(block, None)

    wt: WalletTool = bt.get_pool_wallet_tool()
    puzzle_hash = bytes32(32 * b"\0")
    amount = int_to_bytes(1)
    hint = bytes32(32 * b"\5")
    coin_spent = find_reward_coin(blocks[-1], bt.pool_ph)
    condition_dict = {
        ConditionOpcode.CREATE_COIN: [ConditionWithArgs(ConditionOpcode.CREATE_COIN, [puzzle_hash, amount, hint])]
    }
    tx = wt.generate_signed_transaction(
        uint64(10),
        wt.get_new_puzzlehash(),
        coin_spent,
        condition_dic=condition_dict,
    )

    blocks = bt.get_consecutive_blocks(
        10, block_list_input=blocks, guarantee_transaction_block=True, transaction_data=tx
    )

    for block in blocks[-10:]:
        await full_node_1.full_node.add_block(block, None)

    get_hint = await full_node_1.full_node.hint_store.get_coin_ids(hint)

    assert get_hint[0] == Coin(coin_spent.name(), puzzle_hash, uint64(1)).name()


@pytest.mark.anyio
async def test_counts(db_version: int) -> None:
    async with DBConnection(db_version) as db_wrapper:
        hint_store = await HintStore.create(await CoinStore.create(db_wrapper))
        count = await hint_store.count_hints()
        assert count == 0

        # Add some hint data then test again
        hint_0 = 32 * b"\0"
        hint_1 = 32 * b"\1"
        coin_id_0 = bytes32(32 * b"\4")
        coin_id_1 = bytes32(32 * b"\5")
        hints = [(coin_id_0, hint_0), (coin_id_1, hint_1)]
        await hint_store.add_hints(hints)

        count = await hint_store.count_hints()
        assert count == 2


@pytest.mark.anyio
async def test_limits(db_version: int) -> None:
    async with DBConnection(db_version) as db_wrapper:
        hint_store = await HintStore.create(await CoinStore.create(db_wrapper))

        # Add 200 coins, all with the same hint
        hint = 32 * b"\0"
        for i in range(200):
            coin_id = bytes32((28 * b"\4") + i.to_bytes(4, "big"))
            await hint_store.add_hints([(coin_id, hint)])

        count = await hint_store.count_hints()
        assert count == 200

        for limit in [0, 1, 42, 200]:
            assert len(await hint_store.get_coin_ids(hint, max_items=limit)) == limit

        assert len(await hint_store.get_coin_ids(hint, max_items=10000)) == 200


@pytest.mark.anyio
async def test_multi_batch_limit(db_version: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """get_coin_ids_multi must enforce max_items globally across batches."""
    monkeypatch.setattr("chia.full_node.hint_store.SQLITE_MAX_VARIABLE_NUMBER", 5)

    async with DBConnection(db_version) as db_wrapper:
        hint_store = await HintStore.create(await CoinStore.create(db_wrapper))

        num_hints = 20
        coins_per_hint = 3
        hints_list: list[tuple[bytes32, bytes]] = []
        all_hints: set[bytes] = set()
        for h in range(num_hints):
            hint = bytes(h.to_bytes(1, "big")) + (31 * b"\x00")
            all_hints.add(hint)
            for c in range(coins_per_hint):
                coin_id = bytes32(h.to_bytes(2, "big") + c.to_bytes(2, "big") + (28 * b"\x00"))
                hints_list.append((coin_id, hint))

        await hint_store.add_hints(hints_list)

        total_in_db = num_hints * coins_per_hint
        assert await hint_store.count_hints() == total_in_db

        # Without a limit, all coins are returned.
        result_all = await hint_store.get_coin_ids_multi(all_hints, max_items=total_in_db + 100)
        assert len(result_all) == total_in_db

        # With a limit smaller than total, the global cap must hold.
        max_items = 10
        result_capped = await hint_store.get_coin_ids_multi(all_hints, max_items=max_items)
        assert len(result_capped) <= max_items

        # With max_items=0, nothing is returned.
        assert await hint_store.get_coin_ids_multi(all_hints, max_items=0) == []


@pytest.mark.anyio
async def test_get_coin_ids_by_hints(db_version: int, monkeypatch: pytest.MonkeyPatch) -> None:
    # small batch size, so the query below spans multiple batches
    monkeypatch.setattr("chia.full_node.hint_store.SQLITE_MAX_VARIABLE_NUMBER", 5)

    async with DBConnection(db_version) as db_wrapper:
        hint_store = await HintStore.create(await CoinStore.create(db_wrapper))

        # empty input returns an empty set without opening a transaction
        assert await hint_store.get_coin_ids_by_hints(set()) == set()

        num_hints = 20
        all_hints = [h.to_bytes(1, "big") + (31 * b"\x00") for h in range(num_hints)]
        coin_ids = [bytes32(h.to_bytes(2, "big") + (30 * b"\x00")) for h in range(num_hints)]
        # every hint also maps to a shared coin id, to exercise set dedup
        shared_coin_id = bytes32(32 * b"\x42")
        hints_list = [(coin_id, hint) for coin_id, hint in zip(coin_ids, all_hints)]
        hints_list.extend((shared_coin_id, hint) for hint in all_hints)

        await hint_store.add_hints(hints_list)

        # all hints at once spans multiple batches; the shared coin id shows up once
        result = await hint_store.get_coin_ids_by_hints(all_hints)
        assert result == {*coin_ids, shared_coin_id}

        # any Collection is accepted, e.g. a tuple
        assert await hint_store.get_coin_ids_by_hints(tuple(all_hints[:2])) == {
            coin_ids[0],
            coin_ids[1],
            shared_coin_id,
        }

        # unknown hint yields nothing
        assert await hint_store.get_coin_ids_by_hints([32 * b"\xff"]) == set()


@pytest.mark.anyio
async def test_unsupported_version() -> None:
    with pytest.raises(RuntimeError, match="HintStore does not support database schema v1"):
        async with DBConnection(1) as db_wrapper:
            await HintStore.create(CoinStore(db_wrapper))


@pytest.mark.anyio
async def test_explorer_queries_use_shared_database() -> None:
    async with DBConnection(2) as db_wrapper:
        coin_store = await CoinStore.create(db_wrapper)
        hint_store = await HintStore.create(coin_store)
        # one database, so hints and coin records are visible to the same queries
        assert hint_store.db_wrapper is coin_store.db_wrapper

        ph = std_hash(b"puzzle hash")
        parent = CoinRecord(Coin(std_hash(b"grandparent"), ph, uint64(1)), uint32(1), uint32(2), False, uint64(1000))
        child = CoinRecord(Coin(parent.coin.name(), ph, uint64(1)), uint32(2), uint32(0), False, uint64(1001))
        hinted = CoinRecord(
            Coin(std_hash(b"other parent"), std_hash(b"other ph"), uint64(5)), uint32(3), uint32(0), False, uint64(1)
        )
        await add_coin_records_to_db(coin_store, [parent, child, hinted])
        await hint_store.add_hints([(hinted.coin.name(), ph)])
        async with db_wrapper.writer_maybe_transaction() as conn:
            await conn.execute("UPDATE coin_record SET spent_index=-1 WHERE coin_name=?", (child.coin.name(),))

        names = [parent.coin.name(), child.coin.name(), hinted.coin.name()]
        assert set(await hint_store.get_coin_records_by_puzzle_hash(True, ph)) == {parent, child}
        assert set(await hint_store.get_coin_records_by_puzzle_hashes(False, [ph])) == {child}
        assert set(await coin_store.get_coin_records_by_names(True, names)) == {parent, child, hinted}
        assert await hint_store.get_coin_records_by_parent_ids(True, [parent.coin.name()]) == [child]
        assert await hint_store.get_coin_states_by_puzzle_hashes(True, {ph}) == {parent.coin_state, child.coin_state}
        assert set(await hint_store.get_coin_states_by_ids(True, names)) == {
            parent.coin_state,
            child.coin_state,
            hinted.coin_state,
        }
        # the batch query joins coin_record with hints
        coin_states, next_height = await hint_store.batch_coin_states_by_puzzle_hashes([ph])
        assert set(coin_states) == {parent.coin_state, child.coin_state, hinted.coin_state}
        assert next_height is None
        assert await hint_store.get_unspent_lineage_info_for_puzzle_hash(ph) == UnspentLineageInfo(
            coin_id=child.coin.name(), parent_id=parent.coin.name(), parent_parent_id=parent.coin.parent_coin_info
        )
