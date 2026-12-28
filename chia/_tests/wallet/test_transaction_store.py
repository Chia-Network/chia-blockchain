from __future__ import annotations

import dataclasses
import random
from typing import Any

import pytest
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint8, uint32, uint64

from chia._tests.util.db_connection import DBConnection
from chia.types.blockchain_format.coin import Coin
from chia.types.mempool_inclusion_status import MempoolInclusionStatus
from chia.util.bech32m import encode_puzzle_hash
from chia.util.errors import Err
from chia.wallet.conditions import ConditionValidTimes
from chia.wallet.transaction_record import TransactionRecord, TransactionRecordOld, minimum_send_attempts
from chia.wallet.util.query_filter import TransactionTypeFilter
from chia.wallet.util.transaction_type import TransactionType
from chia.wallet.wallet_transaction_store import (
    WalletTransactionStore,
    get_light_transaction_record,
)

module_seeded_random = random.Random()
module_seeded_random.seed(a=0, version=2)

coin_1 = Coin(bytes32.random(module_seeded_random), bytes32.random(module_seeded_random), uint64(12312))
coin_2 = Coin(bytes32.random(module_seeded_random), bytes32.random(module_seeded_random), uint64(1234))
coin_3 = Coin(bytes32.random(module_seeded_random), bytes32.random(module_seeded_random), uint64(12312 - 1234))

tr1 = TransactionRecord(
    confirmed_at_height=uint32(0),
    created_at_time=uint64(1000),
    to_puzzle_hash=bytes32(bytes32.zeros),
    to_address=encode_puzzle_hash(bytes32(bytes32.zeros), "txch"),
    amount=uint64(1234),
    fee_amount=uint64(12),
    confirmed=False,
    sent=uint32(0),
    spend_bundle=None,
    additions=[coin_2, coin_3],
    removals=[coin_1],
    wallet_id=uint32(1),
    sent_to=[],
    trade_id=bytes32(bytes32.random(module_seeded_random)),
    type=uint32(TransactionType.OUTGOING_TX),
    name=bytes32(bytes32.random(module_seeded_random)),
    memos={},
    valid_times=ConditionValidTimes(),
)

MINIMUM_CONFIG = {
    "network_overrides": {"config": {"testnet": {"address_prefix": "txch"}}},
    "selected_network": "testnet",
}


@pytest.mark.anyio
async def test_add() -> None:
    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)

        assert await store.get_transaction_record(tr1.name) is None
        await store.add_transaction_record(tr1)
        assert await store.get_transaction_record(tr1.name) == tr1


@pytest.mark.anyio
async def test_delete() -> None:
    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)

        await store.add_transaction_record(tr1)
        assert await store.get_transaction_record(tr1.name) == tr1
        await store.delete_transaction_record(tr1.name)
        assert await store.get_transaction_record(tr1.name) is None


@pytest.mark.anyio
async def test_set_confirmed() -> None:
    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)

        await store.add_transaction_record(tr1)
        await store.set_confirmed(tr1.name, uint32(100))

        assert await store.get_transaction_record(tr1.name) == dataclasses.replace(
            tr1, confirmed=True, confirmed_at_height=uint32(100)
        )


@pytest.mark.anyio
async def test_increment_sent_noop(seeded_random: random.Random) -> None:
    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)

        assert (
            await store.increment_sent(
                bytes32(bytes32.random(seeded_random)), "peer1", MempoolInclusionStatus.PENDING, None
            )
            is False
        )


@pytest.mark.anyio
async def test_increment_sent() -> None:
    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)

        await store.add_transaction_record(tr1)
        tr = await store.get_transaction_record(tr1.name)
        assert tr is not None
        assert tr.sent == 0
        assert tr.sent_to == []

        assert await store.increment_sent(tr1.name, "peer1", MempoolInclusionStatus.PENDING, None) is True
        tr = await store.get_transaction_record(tr1.name)
        assert tr is not None
        assert tr.sent == 1
        assert tr.sent_to == [("peer1", uint8(2), None)]

        assert await store.increment_sent(tr1.name, "peer1", MempoolInclusionStatus.SUCCESS, None) is True
        tr = await store.get_transaction_record(tr1.name)
        assert tr is not None
        assert tr.sent == 1
        assert tr.sent_to == [("peer1", uint8(2), None), ("peer1", uint8(1), None)]

        assert await store.increment_sent(tr1.name, "peer2", MempoolInclusionStatus.SUCCESS, None) is True
        tr = await store.get_transaction_record(tr1.name)
        assert tr is not None
        assert tr.sent == 2
        assert tr.sent_to == [("peer1", uint8(2), None), ("peer1", uint8(1), None), ("peer2", uint8(1), None)]


@pytest.mark.anyio
async def test_increment_sent_error() -> None:
    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)

        await store.add_transaction_record(tr1)
        tr = await store.get_transaction_record(tr1.name)
        assert tr is not None
        assert tr.sent == 0
        assert tr.sent_to == []

        await store.increment_sent(tr1.name, "peer1", MempoolInclusionStatus.FAILED, Err.MEMPOOL_NOT_INITIALIZED)
        tr = await store.get_transaction_record(tr1.name)
        assert tr is not None
        assert tr.sent == 1
        assert tr.sent_to == [("peer1", uint8(3), "MEMPOOL_NOT_INITIALIZED")]


@pytest.mark.anyio
async def test_tx_reorged_update() -> None:
    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)

        modified_tr1 = dataclasses.replace(
            tr1, sent=uint32(2), sent_to=[("peer1", uint8(1), None), ("peer2", uint8(1), None)]
        )
        await store.add_transaction_record(modified_tr1)
        tr = await store.get_transaction_record(modified_tr1.name)
        assert tr is not None
        assert tr.sent == 2
        assert tr.sent_to == [("peer1", uint8(1), None), ("peer2", uint8(1), None)]

        await store.tx_reorged(tr)
        tr = await store.get_transaction_record(tr1.name)
        assert tr is not None
        assert tr.sent == 0
        assert tr.sent_to == []


@pytest.mark.anyio
async def test_tx_reorged_add() -> None:
    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)
        modified_tr1 = dataclasses.replace(
            tr1, sent=uint32(2), sent_to=[("peer1", uint8(1), None), ("peer2", uint8(1), None)]
        )
        tr = await store.get_transaction_record(modified_tr1.name)
        assert tr is None
        await store.tx_reorged(modified_tr1)
        tr = await store.get_transaction_record(modified_tr1.name)
        assert tr is not None
        assert tr.sent == 0
        assert tr.sent_to == []


@pytest.mark.anyio
async def test_get_tx_record(seeded_random: random.Random) -> None:
    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)

        tr2 = dataclasses.replace(tr1, name=bytes32.random(seeded_random))
        tr3 = dataclasses.replace(tr1, name=bytes32.random(seeded_random))

        assert await store.get_transaction_record(tr1.name) is None
        await store.add_transaction_record(tr1)
        assert await store.get_transaction_record(tr1.name) == tr1

        assert await store.get_transaction_record(tr2.name) is None
        await store.add_transaction_record(tr2)
        assert await store.get_transaction_record(tr2.name) == tr2

        assert await store.get_transaction_record(tr3.name) is None
        await store.add_transaction_record(tr3)
        assert await store.get_transaction_record(tr3.name) == tr3

        assert await store.get_transaction_record(tr1.name) == tr1
        assert await store.get_transaction_record(tr2.name) == tr2
        assert await store.get_transaction_record(tr3.name) == tr3


@pytest.mark.anyio
async def test_get_farming_rewards(seeded_random: random.Random) -> None:
    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)

        test_trs: list[TransactionRecord] = []
        # tr1 is type OUTGOING_TX

        for conf in [True, False]:
            for type in [
                TransactionType.INCOMING_TX,
                TransactionType.OUTGOING_TX,
                TransactionType.COINBASE_REWARD,
                TransactionType.FEE_REWARD,
                TransactionType.INCOMING_TRADE,
                TransactionType.OUTGOING_TRADE,
            ]:
                test_trs.append(
                    dataclasses.replace(
                        tr1,
                        name=bytes32.random(seeded_random),
                        confirmed=conf,
                        confirmed_at_height=uint32(100 if conf else 0),
                        type=uint32(type.value),
                    )
                )

        for tr in test_trs:
            await store.add_transaction_record(tr)
            assert await store.get_transaction_record(tr.name) == tr

        rewards = await store.get_farming_rewards()
        assert len(rewards) == 2
        assert test_trs[2] in rewards
        assert test_trs[3] in rewards


@pytest.mark.anyio
async def test_get_all_unconfirmed(seeded_random: random.Random) -> None:
    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)

        tr2 = dataclasses.replace(
            tr1, name=bytes32.random(seeded_random), confirmed=True, confirmed_at_height=uint32(100)
        )
        await store.add_transaction_record(tr1)
        await store.add_transaction_record(tr2)
        all_unconfirmed = await store.get_all_unconfirmed()
        assert all_unconfirmed == [get_light_transaction_record(tr1)]


@pytest.mark.anyio
async def test_get_unconfirmed_for_wallet(seeded_random: random.Random) -> None:
    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)

        tr2 = dataclasses.replace(
            tr1, name=bytes32.random(seeded_random), confirmed=True, confirmed_at_height=uint32(100)
        )
        tr3 = dataclasses.replace(tr1, name=bytes32.random(seeded_random), wallet_id=uint32(2))
        tr4 = dataclasses.replace(tr2, name=bytes32.random(seeded_random), wallet_id=uint32(2))
        await store.add_transaction_record(tr1)
        await store.add_transaction_record(tr2)
        await store.add_transaction_record(tr3)
        await store.add_transaction_record(tr4)

        assert await store.get_unconfirmed_for_wallet(1) == [tr1]
        assert await store.get_unconfirmed_for_wallet(2) == [tr3]


@pytest.mark.anyio
async def test_transaction_count_for_wallet(seeded_random: random.Random) -> None:
    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)

        tr2 = dataclasses.replace(tr1, name=bytes32.random(seeded_random), wallet_id=uint32(2))

        # 5 transactions in wallet_id 1
        await store.add_transaction_record(tr1)
        await store.add_transaction_record(dataclasses.replace(tr1, name=bytes32.random(seeded_random)))
        await store.add_transaction_record(dataclasses.replace(tr1, name=bytes32.random(seeded_random)))
        await store.add_transaction_record(dataclasses.replace(tr1, name=bytes32.random(seeded_random)))
        await store.add_transaction_record(dataclasses.replace(tr1, name=bytes32.random(seeded_random)))

        # 2 transactions in wallet_id 2
        await store.add_transaction_record(tr2)
        await store.add_transaction_record(dataclasses.replace(tr2, name=bytes32.random(seeded_random)))

        assert await store.get_transaction_count_for_wallet(1) == 5
        assert await store.get_transaction_count_for_wallet(2) == 2
        assert (
            await store.get_transaction_count_for_wallet(
                1, True, type_filter=TransactionTypeFilter.include([TransactionType.OUTGOING_TX])
            )
            == 0
        )
        assert (
            await store.get_transaction_count_for_wallet(
                1, False, type_filter=TransactionTypeFilter.include([TransactionType.OUTGOING_CLAWBACK])
            )
            == 0
        )
        assert (
            await store.get_transaction_count_for_wallet(
                1, False, type_filter=TransactionTypeFilter.include([TransactionType.OUTGOING_TX])
            )
            == 5
        )


@pytest.mark.anyio
async def test_all_transactions_for_wallet(seeded_random: random.Random) -> None:
    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)

        test_trs: list[TransactionRecord] = []
        for wallet_id in [1, 2]:
            for type in [
                TransactionType.INCOMING_TX,
                TransactionType.OUTGOING_TX,
                TransactionType.COINBASE_REWARD,
                TransactionType.FEE_REWARD,
                TransactionType.INCOMING_TRADE,
                TransactionType.OUTGOING_TRADE,
            ]:
                test_trs.append(
                    dataclasses.replace(
                        tr1,
                        name=bytes32.random(seeded_random),
                        wallet_id=uint32(wallet_id),
                        type=uint32(type.value),
                    )
                )

        for tr in test_trs:
            await store.add_transaction_record(tr)

        assert await store.get_all_transactions_for_wallet(1) == test_trs[:6]
        assert await store.get_all_transactions_for_wallet(2) == test_trs[6:]

        assert await store.get_all_transactions_for_wallet(1, TransactionType.INCOMING_TX) == [test_trs[0]]
        assert await store.get_all_transactions_for_wallet(1, TransactionType.OUTGOING_TX) == [test_trs[1]]
        assert await store.get_all_transactions_for_wallet(1, TransactionType.INCOMING_TRADE) == [test_trs[4]]
        assert await store.get_all_transactions_for_wallet(1, TransactionType.OUTGOING_TRADE) == [test_trs[5]]

        assert await store.get_all_transactions_for_wallet(2, TransactionType.INCOMING_TX) == [test_trs[6]]
        assert await store.get_all_transactions_for_wallet(2, TransactionType.OUTGOING_TX) == [test_trs[7]]
        assert await store.get_all_transactions_for_wallet(2, TransactionType.INCOMING_TRADE) == [test_trs[10]]
        assert await store.get_all_transactions_for_wallet(2, TransactionType.OUTGOING_TRADE) == [test_trs[11]]


def cmp(lhs: list[Any], rhs: list[Any]) -> bool:
    if len(rhs) != len(lhs):
        return False

    for e in lhs:
        if e not in rhs:
            return False
    return True


@pytest.mark.anyio
async def test_get_all_transactions(seeded_random: random.Random) -> None:
    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)

        test_trs: list[TransactionRecord] = []
        assert await store.get_all_transactions() == []
        for wallet_id in [1, 2, 3, 4]:
            test_trs.append(dataclasses.replace(tr1, name=bytes32.random(seeded_random), wallet_id=uint32(wallet_id)))

        for tr in test_trs:
            await store.add_transaction_record(tr)

        all_trs = await store.get_all_transactions()
        assert cmp(all_trs, test_trs)


@pytest.mark.anyio
async def test_get_transaction_above(seeded_random: random.Random) -> None:
    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)

        test_trs: list[TransactionRecord] = []
        assert await store.get_transaction_above(uint32(0)) == []
        for height in range(10):
            test_trs.append(
                dataclasses.replace(tr1, name=bytes32.random(seeded_random), confirmed_at_height=uint32(height))
            )

        for tr in test_trs:
            await store.add_transaction_record(tr)

        for height in range(10):
            trs = await store.get_transaction_above(uint32(height))
            assert cmp(trs, test_trs[height + 1 :])


@pytest.mark.anyio
async def test_get_tx_by_trade_id(seeded_random: random.Random) -> None:
    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)

        tr2 = dataclasses.replace(tr1, name=bytes32.random(seeded_random), trade_id=bytes32.random(seeded_random))
        tr3 = dataclasses.replace(tr1, name=bytes32.random(seeded_random), trade_id=bytes32.random(seeded_random))
        tr4 = dataclasses.replace(tr1, name=bytes32.random(seeded_random))

        assert tr1.trade_id is not None
        assert tr2.trade_id is not None
        assert tr3.trade_id is not None
        assert tr4.trade_id is not None

        assert await store.get_transactions_by_trade_id(tr1.trade_id) == []
        await store.add_transaction_record(tr1)
        assert await store.get_transactions_by_trade_id(tr1.trade_id) == [tr1]

        assert await store.get_transactions_by_trade_id(tr2.trade_id) == []
        await store.add_transaction_record(tr2)
        assert await store.get_transactions_by_trade_id(tr2.trade_id) == [tr2]

        assert await store.get_transactions_by_trade_id(tr3.trade_id) == []
        await store.add_transaction_record(tr3)
        assert await store.get_transactions_by_trade_id(tr3.trade_id) == [tr3]

        # tr1 and tr4 have the same trade_id
        assert await store.get_transactions_by_trade_id(tr4.trade_id) == [tr1]
        await store.add_transaction_record(tr4)
        assert cmp(await store.get_transactions_by_trade_id(tr4.trade_id), [tr1, tr4])

        assert cmp(await store.get_transactions_by_trade_id(tr1.trade_id), [tr1, tr4])
        assert await store.get_transactions_by_trade_id(tr2.trade_id) == [tr2]
        assert await store.get_transactions_by_trade_id(tr3.trade_id) == [tr3]
        assert cmp(await store.get_transactions_by_trade_id(tr4.trade_id), [tr1, tr4])


@pytest.mark.anyio
async def test_rollback_to_block(seeded_random: random.Random) -> None:
    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)

        test_trs: list[TransactionRecord] = []
        for height in range(10):
            test_trs.append(
                dataclasses.replace(tr1, name=bytes32.random(seeded_random), confirmed_at_height=uint32(height))
            )

        for tr in test_trs:
            await store.add_transaction_record(tr)

        await store.rollback_to_block(uint32(6))
        all_trs = await store.get_all_transactions()
        assert cmp(all_trs, test_trs[:7])

        await store.rollback_to_block(uint32(5))
        all_trs = await store.get_all_transactions()
        assert cmp(all_trs, test_trs[:6])


@pytest.mark.anyio
async def test_delete_unconfirmed(seeded_random: random.Random) -> None:
    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)

        tr2 = dataclasses.replace(tr1, name=bytes32.random(seeded_random), confirmed=True)
        tr3 = dataclasses.replace(tr1, name=bytes32.random(seeded_random), confirmed=True, wallet_id=uint32(2))
        tr4 = dataclasses.replace(tr1, name=bytes32.random(seeded_random), wallet_id=uint32(2))
        tr5 = dataclasses.replace(
            tr1,
            name=bytes32.random(seeded_random),
            wallet_id=uint32(2),
            type=uint32(TransactionType.INCOMING_CLAWBACK_RECEIVE.value),
        )

        await store.add_transaction_record(tr1)
        await store.add_transaction_record(tr2)
        await store.add_transaction_record(tr3)
        await store.add_transaction_record(tr4)
        await store.add_transaction_record(tr5)

        assert cmp(await store.get_all_transactions(), [tr1, tr2, tr3, tr4, tr5])
        await store.delete_unconfirmed_transactions(1)
        assert cmp(await store.get_all_transactions(), [tr2, tr3, tr4, tr5])
        await store.delete_unconfirmed_transactions(2)
        assert cmp(await store.get_all_transactions(), [tr2, tr3, tr5])


@pytest.mark.anyio
async def test_get_transactions_between_confirmed(seeded_random: random.Random) -> None:
    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)

        tr2 = dataclasses.replace(
            tr1, name=bytes32.random(seeded_random), confirmed=True, confirmed_at_height=uint32(1)
        )
        tr3 = dataclasses.replace(
            tr1, name=bytes32.random(seeded_random), confirmed=True, confirmed_at_height=uint32(2)
        )
        tr4 = dataclasses.replace(
            tr1, name=bytes32.random(seeded_random), confirmed=True, confirmed_at_height=uint32(3)
        )
        tr5 = dataclasses.replace(
            tr1, name=bytes32.random(seeded_random), confirmed=True, confirmed_at_height=uint32(4)
        )
        tr6 = dataclasses.replace(
            tr1,
            name=bytes32.random(seeded_random),
            confirmed_at_height=uint32(5),
            type=uint32(TransactionType.COINBASE_REWARD.value),
        )

        await store.add_transaction_record(tr1)
        await store.add_transaction_record(tr2)
        await store.add_transaction_record(tr3)
        await store.add_transaction_record(tr4)
        await store.add_transaction_record(tr5)

        # Test confirmed filter
        assert await store.get_transactions_between(1, 0, 100, confirmed=True) == [tr2, tr3, tr4, tr5]
        assert await store.get_transactions_between(1, 0, 100, confirmed=False) == [tr1]

        # test different limits
        assert await store.get_transactions_between(1, 0, 1) == [tr1]
        assert await store.get_transactions_between(1, 0, 2) == [tr1, tr2]
        assert await store.get_transactions_between(1, 0, 3) == [tr1, tr2, tr3]
        assert await store.get_transactions_between(1, 0, 100) == [tr1, tr2, tr3, tr4, tr5]

        # test different start offsets
        assert await store.get_transactions_between(1, 1, 100) == [tr2, tr3, tr4, tr5]
        assert await store.get_transactions_between(1, 2, 100) == [tr3, tr4, tr5]
        assert await store.get_transactions_between(1, 3, 100) == [tr4, tr5]

        # wallet 2 is empty
        assert await store.get_transactions_between(2, 0, 100) == []

        # reverse

        # test different limits
        assert await store.get_transactions_between(1, 0, 1, reverse=True) == [tr5]
        assert await store.get_transactions_between(1, 0, 2, reverse=True) == [tr5, tr4]
        assert await store.get_transactions_between(1, 0, 3, reverse=True) == [tr5, tr4, tr3]
        assert await store.get_transactions_between(1, 0, 100, reverse=True) == [tr5, tr4, tr3, tr2, tr1]

        # test different start offsets
        assert await store.get_transactions_between(1, 1, 100, reverse=True) == [tr4, tr3, tr2, tr1]
        assert await store.get_transactions_between(1, 2, 100, reverse=True) == [tr3, tr2, tr1]
        assert await store.get_transactions_between(1, 3, 100, reverse=True) == [tr2, tr1]

        # test type filter (coinbase reward)
        await store.add_transaction_record(tr6)
        assert await store.get_transactions_between(
            1, 0, 1, reverse=True, type_filter=TransactionTypeFilter.include([TransactionType.COINBASE_REWARD])
        ) == [tr6]
        assert await store.get_transactions_between(
            1, 0, 1, reverse=True, type_filter=TransactionTypeFilter.exclude([TransactionType.COINBASE_REWARD])
        ) == [tr5]
        assert (
            await store.get_transactions_between(1, 0, 100, reverse=True, type_filter=TransactionTypeFilter.include([]))
            == []
        )
        assert await store.get_transactions_between(
            1, 0, 100, reverse=True, type_filter=TransactionTypeFilter.exclude([])
        ) == [
            tr6,
            tr5,
            tr4,
            tr3,
            tr2,
            tr1,
        ]
        assert await store.get_transactions_between(
            1,
            0,
            100,
            reverse=True,
            type_filter=TransactionTypeFilter.include([TransactionType.COINBASE_REWARD, TransactionType.OUTGOING_TX]),
        ) == [tr6, tr5, tr4, tr3, tr2, tr1]


@pytest.mark.anyio
async def test_get_transactions_between_relevance(seeded_random: random.Random) -> None:
    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)

        t1 = dataclasses.replace(
            tr1,
            name=bytes32.random(seeded_random),
            confirmed=False,
            confirmed_at_height=uint32(2),
            created_at_time=uint64(1000),
        )
        t2 = dataclasses.replace(
            tr1,
            name=bytes32.random(seeded_random),
            confirmed=False,
            confirmed_at_height=uint32(2),
            created_at_time=uint64(999),
        )
        t3 = dataclasses.replace(
            tr1,
            name=bytes32.random(seeded_random),
            confirmed=False,
            confirmed_at_height=uint32(1),
            created_at_time=uint64(1000),
        )
        t4 = dataclasses.replace(
            tr1,
            name=bytes32.random(seeded_random),
            confirmed=False,
            confirmed_at_height=uint32(1),
            created_at_time=uint64(999),
        )

        t5 = dataclasses.replace(
            tr1,
            name=bytes32.random(seeded_random),
            confirmed=True,
            confirmed_at_height=uint32(2),
            created_at_time=uint64(1000),
        )
        t6 = dataclasses.replace(
            tr1,
            name=bytes32.random(seeded_random),
            confirmed=True,
            confirmed_at_height=uint32(2),
            created_at_time=uint64(999),
        )
        t7 = dataclasses.replace(
            tr1,
            name=bytes32.random(seeded_random),
            confirmed=True,
            confirmed_at_height=uint32(1),
            created_at_time=uint64(1000),
        )
        t8 = dataclasses.replace(
            tr1,
            name=bytes32.random(seeded_random),
            confirmed=True,
            confirmed_at_height=uint32(1),
            created_at_time=uint64(999),
        )

        await store.add_transaction_record(t1)
        await store.add_transaction_record(t2)
        await store.add_transaction_record(t3)
        await store.add_transaction_record(t4)
        await store.add_transaction_record(t5)
        await store.add_transaction_record(t6)
        await store.add_transaction_record(t7)
        await store.add_transaction_record(t8)

        # test different limits
        assert await store.get_transactions_between(1, 0, 1, sort_key="RELEVANCE") == [t1]
        assert await store.get_transactions_between(1, 0, 2, sort_key="RELEVANCE") == [t1, t2]
        assert await store.get_transactions_between(1, 0, 3, sort_key="RELEVANCE") == [t1, t2, t3]
        assert await store.get_transactions_between(1, 0, 100, sort_key="RELEVANCE") == [t1, t2, t3, t4, t5, t6, t7, t8]

        # test different start offsets
        assert await store.get_transactions_between(1, 1, 100, sort_key="RELEVANCE") == [t2, t3, t4, t5, t6, t7, t8]
        assert await store.get_transactions_between(1, 2, 100, sort_key="RELEVANCE") == [t3, t4, t5, t6, t7, t8]
        assert await store.get_transactions_between(1, 3, 100, sort_key="RELEVANCE") == [t4, t5, t6, t7, t8]
        assert await store.get_transactions_between(1, 4, 100, sort_key="RELEVANCE") == [t5, t6, t7, t8]

        # wallet 2 is empty
        assert await store.get_transactions_between(2, 0, 100, sort_key="RELEVANCE") == []

        # reverse

        # test different limits
        assert await store.get_transactions_between(1, 0, 1, sort_key="RELEVANCE", reverse=True) == [t8]
        assert await store.get_transactions_between(1, 0, 2, sort_key="RELEVANCE", reverse=True) == [t8, t7]
        assert await store.get_transactions_between(1, 0, 3, sort_key="RELEVANCE", reverse=True) == [t8, t7, t6]
        assert await store.get_transactions_between(1, 0, 100, sort_key="RELEVANCE", reverse=True) == [
            t8,
            t7,
            t6,
            t5,
            t4,
            t3,
            t2,
            t1,
        ]

        # test different start offsets
        assert await store.get_transactions_between(1, 1, 100, sort_key="RELEVANCE", reverse=True) == [
            t7,
            t6,
            t5,
            t4,
            t3,
            t2,
            t1,
        ]
        assert await store.get_transactions_between(1, 2, 100, sort_key="RELEVANCE", reverse=True) == [
            t6,
            t5,
            t4,
            t3,
            t2,
            t1,
        ]
        assert await store.get_transactions_between(1, 3, 100, sort_key="RELEVANCE", reverse=True) == [
            t5,
            t4,
            t3,
            t2,
            t1,
        ]


@pytest.mark.anyio
async def test_get_transactions_between_to_puzzle_hash(seeded_random: random.Random) -> None:
    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)

        ph1 = bytes32.random(seeded_random)
        ad1 = encode_puzzle_hash(ph1, "txch")
        ph2 = bytes32.random(seeded_random)
        ad2 = encode_puzzle_hash(ph2, "txch")

        tr2 = dataclasses.replace(
            tr1, name=bytes32.random(seeded_random), confirmed_at_height=uint32(1), to_puzzle_hash=ph1, to_address=ad1
        )
        tr3 = dataclasses.replace(
            tr1, name=bytes32.random(seeded_random), confirmed_at_height=uint32(2), to_puzzle_hash=ph1, to_address=ad1
        )
        tr4 = dataclasses.replace(
            tr1, name=bytes32.random(seeded_random), confirmed_at_height=uint32(3), to_puzzle_hash=ph2, to_address=ad2
        )
        tr5 = dataclasses.replace(
            tr1, name=bytes32.random(seeded_random), confirmed_at_height=uint32(4), to_puzzle_hash=ph2, to_address=ad2
        )

        await store.add_transaction_record(tr1)
        await store.add_transaction_record(tr2)
        await store.add_transaction_record(tr3)
        await store.add_transaction_record(tr4)
        await store.add_transaction_record(tr5)

        # test different limits
        assert await store.get_transactions_between(1, 0, 100, to_puzzle_hash=ph1) == [tr2, tr3]
        assert await store.get_transactions_between(1, 0, 100, to_puzzle_hash=ph2) == [tr4, tr5]

        # test different start offsets
        assert await store.get_transactions_between(1, 1, 100, to_puzzle_hash=ph1) == [tr3]
        assert await store.get_transactions_between(1, 1, 100, to_puzzle_hash=ph2) == [tr5]

        # reverse

        # test different limits
        assert await store.get_transactions_between(1, 0, 100, to_puzzle_hash=ph1, reverse=True) == [tr3, tr2]
        assert await store.get_transactions_between(1, 0, 100, to_puzzle_hash=ph2, reverse=True) == [tr5, tr4]

        # test different start offsets
        assert await store.get_transactions_between(1, 1, 100, to_puzzle_hash=ph1, reverse=True) == [tr2]
        assert await store.get_transactions_between(1, 1, 100, to_puzzle_hash=ph2, reverse=True) == [tr4]


@pytest.mark.anyio
async def test_get_not_sent(seeded_random: random.Random) -> None:
    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)

        tr2 = dataclasses.replace(
            tr1, name=bytes32.random(seeded_random), confirmed=True, confirmed_at_height=uint32(1)
        )
        tr3 = dataclasses.replace(tr1, name=bytes32.random(seeded_random))
        tr4 = dataclasses.replace(tr1, name=bytes32.random(seeded_random))

        await store.add_transaction_record(tr1)
        await store.add_transaction_record(tr2)
        await store.add_transaction_record(tr3)
        await store.add_transaction_record(tr4)

        not_sent = await store.get_not_sent()
        assert cmp(not_sent, [tr1, tr3, tr4])

        not_sent = await store.get_not_sent()
        assert cmp(not_sent, [tr1, tr3, tr4])

        not_sent = await store.get_not_sent()
        assert cmp(not_sent, [tr1, tr3, tr4])

        not_sent = await store.get_not_sent()
        assert cmp(not_sent, [tr1, tr3, tr4])

        not_sent = await store.get_not_sent()
        assert cmp(not_sent, [tr1, tr3, tr4])

        not_sent = await store.get_not_sent()
        assert cmp(not_sent, [tr1, tr3, tr4])

        # the 7th time we call this function, we don't get any unsent txs
        not_sent = await store.get_not_sent()
        assert cmp(not_sent, [])


@pytest.mark.anyio
async def test_get_not_sent_include_accepted_does_not_persist(seeded_random: random.Random) -> None:
    """include_accepted_txs returns stored rows and only updates the in-memory throttle.

    Filtering SUCCESS/PENDING for a retry belongs to the resend caller. Persisting
    that filter cleared mempool acks and set sent=1 on records that were never
    submitted, including clawback incoming rows (those are skipped when sent > 0).
    """
    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)
        sent_to = [
            ("peer-ok", uint8(MempoolInclusionStatus.SUCCESS), None),
            ("peer-pending", uint8(MempoolInclusionStatus.PENDING), None),
            ("peer-bad", uint8(MempoolInclusionStatus.FAILED), Err.GENERATOR_RUNTIME_ERROR.name),
        ]
        accepted = dataclasses.replace(
            tr1,
            name=bytes32.random(seeded_random),
            sent=uint32(4),
            sent_to=sent_to,
        )
        clawback = dataclasses.replace(
            tr1,
            name=bytes32.random(seeded_random),
            sent=uint32(0),
            sent_to=[],
            type=uint32(TransactionType.INCOMING_CLAWBACK_RECEIVE),
            spend_bundle=None,
        )
        plain = dataclasses.replace(tr1, name=bytes32.random(seeded_random), sent=uint32(0), sent_to=[])
        await store.add_transaction_record(accepted)
        await store.add_transaction_record(clawback)
        await store.add_transaction_record(plain)

        returned = await store.get_not_sent(include_accepted_txs=True)
        assert cmp(returned, [accepted, clawback, plain])

        for original in (accepted, clawback, plain):
            stored = await store.get_transaction_record(original.name)
            assert stored == original
        record = await store.get_transaction_record(accepted.name)
        assert record is not None
        assert record.is_in_mempool()
        # Clawback claims treat sent > 0 as "already in a pending spend".
        record = await store.get_transaction_record(clawback.name)
        assert record is not None
        assert record.sent == 0

        # include_accepted sets the throttle to 1. The next calls still return
        # the row while the count is below minimum_send_attempts, and the
        # stored ack stays put the whole time.
        for _ in range(minimum_send_attempts - 1):
            again = await store.get_not_sent()
            assert accepted in again
            assert await store.get_transaction_record(accepted.name) == accepted
        assert accepted not in await store.get_not_sent()
        assert await store.get_transaction_record(accepted.name) == accepted
        assert await store.get_transaction_record(clawback.name) == clawback


@pytest.mark.anyio
async def test_transaction_record_is_valid() -> None:
    invalid_attempts: list[tuple[str, uint8, str | None]] = []
    # The tx should be valid as long as we don't have minimum_send_attempts failed attempts
    while len(invalid_attempts) < minimum_send_attempts:
        assert dataclasses.replace(tr1, sent_to=invalid_attempts).is_valid()
        invalid_attempts.append(("peer", uint8(MempoolInclusionStatus.FAILED), None))
    # The tx should be invalid now with more than minimum failed attempts
    assert len(invalid_attempts) == minimum_send_attempts
    assert not dataclasses.replace(tr1, sent_to=invalid_attempts).is_valid()
    mempool_success = ("success", uint8(MempoolInclusionStatus.SUCCESS), None)
    low_fee = ("low_fee", uint8(MempoolInclusionStatus.FAILED), Err.INVALID_FEE_LOW_FEE.name)
    close_to_zero = (
        "close_to_zero",
        uint8(MempoolInclusionStatus.FAILED),
        Err.INVALID_FEE_TOO_CLOSE_TO_ZERO.name,
    )
    # But it should become valid with one of the above attempts
    assert dataclasses.replace(tr1, sent_to=[*invalid_attempts, mempool_success]).is_valid()
    assert dataclasses.replace(tr1, sent_to=[*invalid_attempts, low_fee]).is_valid()
    assert dataclasses.replace(tr1, sent_to=[*invalid_attempts, close_to_zero]).is_valid()
    # Pending attempts should not count towards the failure threshold
    pending_attempts: list[tuple[str, uint8, str | None]] = [
        (f"peer{i}", uint8(MempoolInclusionStatus.PENDING), None) for i in range(minimum_send_attempts + 1)
    ]
    assert dataclasses.replace(tr1, sent_to=pending_attempts).is_valid()
    below_threshold: list[tuple[str, uint8, str | None]] = [
        *pending_attempts,
        *[("failed", uint8(MempoolInclusionStatus.FAILED), None) for _ in range(minimum_send_attempts - 1)],
    ]
    assert dataclasses.replace(tr1, sent_to=below_threshold).is_valid()
    # Only FAILED entries count towards the threshold
    mixed_attempts: list[tuple[str, uint8, str | None]] = [
        *pending_attempts,
        *[("failed", uint8(MempoolInclusionStatus.FAILED), None) for _ in range(minimum_send_attempts)],
    ]
    assert not dataclasses.replace(tr1, sent_to=mixed_attempts).is_valid()


@pytest.mark.anyio
async def test_increment_sent_pending_retries_stay_unconfirmed_and_dedup() -> None:
    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)
        await store.add_transaction_record(tr1)

        peers = [f"peer{i}" for i in range(minimum_send_attempts + 1)]
        for peer in peers:
            assert await store.increment_sent(tr1.name, peer, MempoolInclusionStatus.PENDING, None) is True
            assert await store.increment_sent(tr1.name, peer, MempoolInclusionStatus.PENDING, None) is True
        assert await store.increment_sent(tr1.name, "peer0", MempoolInclusionStatus.SUCCESS, None) is True
        assert await store.increment_sent(tr1.name, "peer0", MempoolInclusionStatus.SUCCESS, None) is True

        tr = await store.get_transaction_record(tr1.name)
        assert tr is not None
        assert tr.confirmed is False
        assert tr.is_valid()
        assert tr.sent_to.count(("peer0", uint8(MempoolInclusionStatus.PENDING), None)) == 1
        assert tr.sent_to.count(("peer0", uint8(MempoolInclusionStatus.SUCCESS), None)) == 1
        assert len(tr.sent_to) == len(peers) + 1

    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)
        await store.add_transaction_record(tr1)

        for _ in range(minimum_send_attempts):
            assert (
                await store.increment_sent(
                    tr1.name, "peer1", MempoolInclusionStatus.FAILED, Err.MEMPOOL_NOT_INITIALIZED
                )
                is True
            )

        tr = await store.get_transaction_record(tr1.name)
        assert tr is not None
        assert tr.confirmed is True
        assert tr.confirmed_at_height == uint32(0)
        assert not tr.is_valid()
        assert (
            tr.sent_to
            == [("peer1", uint8(MempoolInclusionStatus.FAILED), Err.MEMPOOL_NOT_INITIALIZED.name)]
            * minimum_send_attempts
        )


@pytest.mark.anyio
async def test_valid_times_migration() -> None:
    async with DBConnection(1) as db_wrapper:
        async with db_wrapper.writer_maybe_transaction() as conn:
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS transaction_record("
                " transaction_record blob,"
                " bundle_id text PRIMARY KEY,"
                " confirmed_at_height bigint,"
                " created_at_time bigint,"
                " to_puzzle_hash text,"
                " amount blob,"
                " fee_amount blob,"
                " confirmed int,"
                " sent int,"
                " wallet_id bigint,"
                " trade_id text,"
                " type int)"
            )

        old_record = TransactionRecordOld(
            confirmed_at_height=uint32(0),
            created_at_time=uint64(1000000000),
            to_puzzle_hash=bytes32.zeros,
            amount=uint64(0),
            fee_amount=uint64(0),
            confirmed=False,
            sent=uint32(10),
            spend_bundle=None,
            additions=[],
            removals=[],
            wallet_id=uint32(1),
            sent_to=[],
            trade_id=None,
            type=uint32(TransactionType.INCOMING_TX.value),
            name=bytes32.zeros,
            memos={},
        )

        async with db_wrapper.writer_maybe_transaction() as conn:
            await conn.execute_insert(
                "INSERT OR REPLACE INTO transaction_record VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    bytes(old_record),
                    old_record.name,
                    old_record.confirmed_at_height,
                    old_record.created_at_time,
                    old_record.to_puzzle_hash.hex(),
                    old_record.amount.stream_to_bytes(),
                    old_record.fee_amount.stream_to_bytes(),
                    int(old_record.confirmed),
                    old_record.sent,
                    old_record.wallet_id,
                    old_record.trade_id,
                    old_record.type,
                ),
            )

        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)
        rec = await store.get_transaction_record(old_record.name)
        assert rec is not None
        assert rec.valid_times == ConditionValidTimes()


@pytest.mark.anyio
async def test_large_tx_record_query() -> None:
    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, MINIMUM_CONFIG)
        tx_records_to_insert = []
        name = None
        for _ in range(db_wrapper.host_parameter_limit + 1):
            name = bytes32.random()
            record = TransactionRecordOld(
                confirmed_at_height=uint32(0),
                created_at_time=uint64(1000000000),
                to_puzzle_hash=bytes32.zeros,
                amount=uint64(0),
                fee_amount=uint64(0),
                confirmed=False,
                sent=uint32(10),
                spend_bundle=None,
                additions=[],
                removals=[],
                wallet_id=uint32(1),
                sent_to=[],
                trade_id=None,
                type=uint32(TransactionType.INCOMING_TX.value),
                name=name,
                memos={},
            )
            tx_records_to_insert.append(
                (
                    bytes(record),
                    record.name,
                    record.confirmed_at_height,
                    record.created_at_time,
                    record.to_puzzle_hash.hex(),
                    record.amount.stream_to_bytes(),
                    record.fee_amount.stream_to_bytes(),
                    int(record.confirmed),
                    record.sent,
                    record.wallet_id,
                    record.trade_id,
                    record.type,
                )
            )
        async with db_wrapper.writer_maybe_transaction() as conn:
            await conn.executemany(
                "INSERT INTO transaction_record VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", tx_records_to_insert
            )
            # Insert a specific tx_times item for the last transaction_record item
            await conn.execute(
                "INSERT INTO tx_times VALUES (?, ?)", (name, bytes(ConditionValidTimes(min_height=uint32(42))))
            )

        all_transactions = await store.get_all_transactions_for_wallet(1)
        assert len(all_transactions) == db_wrapper.host_parameter_limit + 1
        # Check that all transaction record items have correct valid times
        empty_valid_times = ConditionValidTimes()
        assert all(tx.valid_times == empty_valid_times for tx in all_transactions[:-1])
        assert all_transactions[-1].valid_times.min_height == uint32(42)
