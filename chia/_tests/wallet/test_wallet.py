from __future__ import annotations

import dataclasses
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from chia_rs import AugSchemeMPL, Coin, CoinSpend, G1Element, G2Element
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint8, uint16, uint32, uint64

from chia._tests.cmds.test_cmd_framework import check_click_parsing
from chia._tests.conftest import ConsensusMode
from chia._tests.environments.wallet import (
    STANDARD_TX_ENDPOINT_ARGS,
    WalletEnvironment,
    WalletStateTransition,
    WalletTestFramework,
)
from chia._tests.util.time_out_assert import time_out_assert
from chia.cmds.cmd_classes import ChiaCliContext
from chia.cmds.cmd_helpers import NeedsWalletRPC
from chia.cmds.param_types import CliAddress, CliAmount
from chia.cmds.wallet import (
    AddTokenCMD,
    CancelOfferCMD,
    CheckWalletCMD,
    ClawbackCMD,
    DeleteUnconfirmedTransactionsCMD,
    GetAddressCMD,
    GetDerivationIndexCMD,
    GetOffersCMD,
    GetTransactionCMD,
    GetTransactionsCMD,
    MakeOfferCMD,
    SendCMD,
    ShowCMD,
    SignMessageCMD,
    TakeOfferCMD,
    UpdateDerivationIndexCMD,
)
from chia.server.server import ChiaServer
from chia.simulator.block_tools import BlockTools
from chia.simulator.full_node_simulator import FullNodeSimulator
from chia.simulator.simulator_protocol import ReorgProtocol
from chia.types.blockchain_format.program import Program
from chia.types.peer_info import PeerInfo
from chia.types.signing_mode import CHIP_0002_SIGN_MESSAGE_PREFIX
from chia.util.bech32m import encode_puzzle_hash
from chia.util.byte_types import hexstr_to_bytes
from chia.util.errors import Err
from chia.wallet.derive_keys import master_sk_to_wallet_sk
from chia.wallet.estimate_fees import estimate_fees
from chia.wallet.puzzles.clawback.metadata import AutoClaimSettings
from chia.wallet.transaction_record import TransactionRecord
from chia.wallet.transaction_sorting import SortKey
from chia.wallet.util.address_type import AddressType
from chia.wallet.util.compute_additions import compute_additions
from chia.wallet.util.query_filter import TransactionTypeFilter
from chia.wallet.util.transaction_type import TransactionType
from chia.wallet.util.tx_config import DEFAULT_TX_CONFIG
from chia.wallet.util.wallet_types import CoinType, WalletType
from chia.wallet.wallet_node import WalletNode, get_wallet_db_path
from chia.wallet.wallet_request_types import (
    GetCoinRecords,
    GetTransactionMemo,
    GetTransactions,
    SignMessageByAddress,
    SpendClawbackCoins,
)


async def run_send_cmd(
    wallet_environments: WalletTestFramework,
    env: WalletEnvironment,
    *,
    amount: uint64,
    puzzle_hash: bytes32,
    clawback_time: int = 0,
    memo: str | None = None,
) -> list[TransactionRecord]:
    wallet_id = int(env.xch_wallet.id())
    previous_transaction_ids = {
        transaction.name for transaction in await env.wallet_state_manager.get_all_transactions(wallet_id)
    }
    await SendCMD(
        **{
            **wallet_environments.cmd_tx_endpoint_args(env),
            "wallet_id": wallet_id,
            "amount": CliAmount(mojos=True, amount=amount),
            "memo": memo,
            "address": CliAddress(
                puzzle_hash=puzzle_hash,
                original_address=env.wallet_state_manager.encode_puzzle_hash(puzzle_hash),
                address_type=AddressType.XCH,
            ),
            "override": False,
            "clawback_time": clawback_time,
            "push": True,
        }
    ).run()
    return [
        transaction
        for transaction in await env.wallet_state_manager.get_all_transactions(wallet_id)
        if transaction.name not in previous_transaction_ids and transaction.spend_bundle is not None
    ]


async def run_clawback_cmd(
    wallet_environments: WalletTestFramework,
    env: WalletEnvironment,
    *,
    coin_ids: list[bytes32],
    fee: uint64 = uint64(0),
) -> list[TransactionRecord]:
    wallet_id = int(env.xch_wallet.id())
    previous_transaction_ids = {
        transaction.name for transaction in await env.wallet_state_manager.get_all_transactions(wallet_id)
    }
    await ClawbackCMD(
        **{
            **wallet_environments.cmd_tx_endpoint_args(env),
            "wallet_id": wallet_id,
            "tx_ids": ",".join(coin_id.hex() for coin_id in coin_ids),
            "fee": fee,
            "force": False,
            "push": True,
        }
    ).run()
    return [
        transaction
        for transaction in await env.wallet_state_manager.get_all_transactions(wallet_id)
        if transaction.name not in previous_transaction_ids and transaction.spend_bundle is not None
    ]


def outgoing_xch_with_change(debit: int, *, inputs: int = 1, change_coins: int = 1) -> WalletStateTransition:
    """Spend XCH with change, including any fee in the debit."""
    return WalletStateTransition(
        pre_block_balance_updates={
            1: {
                "unconfirmed_wallet_balance": -debit,
                "<=#spendable_balance": -debit,
                "<=#max_send_amount": -debit,
                ">=#pending_change": 1,
                "pending_coin_removal_count": inputs,
            }
        },
        post_block_balance_updates={
            1: {
                "confirmed_wallet_balance": -debit,
                ">=#spendable_balance": 1,
                ">=#max_send_amount": 1,
                "<=#pending_change": -1,
                "pending_coin_removal_count": -inputs,
                "unspent_coin_count": change_coins - inputs,
            }
        },
    )


def incoming_xch(amount: int) -> WalletStateTransition:
    return WalletStateTransition(
        post_block_balance_updates={
            1: {
                "confirmed_wallet_balance": amount,
                "unconfirmed_wallet_balance": amount,
                "spendable_balance": amount,
                "max_send_amount": amount,
                "unspent_coin_count": 1,
            }
        }
    )


async def check_invalid_clawback_claims(
    wallet_environments: WalletTestFramework, recipient: WalletEnvironment, coin_id: bytes32
) -> None:
    wsm = recipient.wallet_state_manager

    async def assert_no_claim(requested_id: bytes32) -> None:
        response = await recipient.rpc_client.spend_clawback_coins(
            SpendClawbackCoins(coin_ids=[requested_id]), tx_config=wallet_environments.tx_config
        )
        assert response.transaction_ids == []

    await assert_no_claim(bytes32.zeros)
    record = await wsm.coin_store.get_coin_record(coin_id)
    assert record is not None
    await wsm.coin_store.add_coin_record(dataclasses.replace(record, wallet_type=WalletType.CAT))
    await assert_no_claim(coin_id)
    await wsm.coin_store.add_coin_record(dataclasses.replace(record, metadata=None))
    await assert_no_claim(coin_id)
    await wsm.coin_store.add_coin_record(record)

    # Neither a missing transaction record nor a transaction for a coin the wallet
    # cannot spend should produce a claim.
    fake_coin = Coin(record.coin.parent_coin_info, bytes32.zeros, record.coin.amount)
    await wsm.coin_store.add_coin_record(dataclasses.replace(record, coin=fake_coin))
    await assert_no_claim(fake_coin.name())
    farmed_tx = (await wsm.tx_store.get_farming_rewards())[0]
    await wsm.tx_store.add_transaction_record(dataclasses.replace(farmed_tx, name=fake_coin.name()))
    await assert_no_claim(fake_coin.name())
    await wsm.tx_store.delete_transaction_record(fake_coin.name())
    await wsm.coin_store.delete_coin_record(fake_coin.name())


class TestWalletSimulator:
    @pytest.mark.parametrize(
        "wallet_environments",
        [{"num_environments": 2, "blocks_needed": [2, 1], "reuse_puzhash": True}],
        indirect=True,
    )
    @pytest.mark.limit_consensus_modes(reason="irrelevant")
    @pytest.mark.anyio
    async def test_wallet_clawback_claim_auto(self, wallet_environments: WalletTestFramework) -> None:
        sender, recipient = wallet_environments.environments
        tx_amount = uint64(500)
        async with recipient.wallet_state_manager.new_action_scope(wallet_environments.tx_config, push=True) as scope:
            recipient_ph = await scope.get_puzzle_hash(recipient.wallet_state_manager)

        async def check_unspent(count: int) -> None:
            for env in (sender, recipient):
                await time_out_assert(
                    20, env.wallet_state_manager.coin_store.count_small_unspent, count, 2 * tx_amount, CoinType.CLAWBACK
                )

        async def confirm_auto_claim(batch_sizes: list[int]) -> None:
            count = sum(batch_sizes)
            total = tx_amount * count
            # One block triggers automatic submission. The next confirms the claim(s).
            await wallet_environments.process_pending_states(
                [
                    WalletStateTransition(),
                    WalletStateTransition(
                        post_block_balance_updates={
                            1: {
                                "unconfirmed_wallet_balance": total,
                                "pending_change": total,
                                "pending_coin_removal_count": count,
                            }
                        }
                    ),
                ],
                reorg_exempt=True,
            )
            pending = await recipient.wallet_state_manager.tx_store.get_unconfirmed_for_wallet(
                recipient.xch_wallet.id()
            )
            claim_amounts = [tx.amount for tx in pending if tx.type == TransactionType.OUTGOING_CLAWBACK.value]
            assert sorted(claim_amounts) == sorted(tx_amount * size for size in batch_sizes)
            await wallet_environments.process_pending_states(
                [
                    WalletStateTransition(),
                    WalletStateTransition(
                        post_block_balance_updates={
                            1: {
                                "confirmed_wallet_balance": total,
                                "spendable_balance": total,
                                "max_send_amount": total,
                                "unspent_coin_count": count,
                                "pending_change": -total,
                                "pending_coin_removal_count": -count,
                            }
                        }
                    ),
                ]
            )

        for _ in range(3):
            await run_send_cmd(
                wallet_environments, sender, amount=tx_amount, puzzle_hash=recipient_ph, clawback_time=10
            )
        await wallet_environments.process_pending_states(
            [outgoing_xch_with_change(3 * tx_amount, inputs=3, change_coins=3), WalletStateTransition()]
        )
        await check_unspent(3)

        [tx_bad] = await run_send_cmd(
            wallet_environments, sender, amount=tx_amount, puzzle_hash=recipient_ph, clawback_time=10
        )
        await wallet_environments.process_pending_states([outgoing_xch_with_change(tx_amount), WalletStateTransition()])
        [bad_coin] = [coin for coin in tx_bad.additions if coin.amount == tx_amount]
        store = recipient.wallet_state_manager.coin_store
        record = await store.get_coin_record(bad_coin.name())
        assert record is not None
        await store.add_coin_record(dataclasses.replace(record, metadata=None))

        original_settings = AutoClaimSettings.from_json_dict(recipient.wallet_state_manager.config["auto_claim"])
        await recipient.rpc_client.set_auto_claim(AutoClaimSettings(enabled=True, batch_size=uint16(2)))
        assert await recipient.rpc_client.get_auto_claim() == dataclasses.replace(
            original_settings, enabled=True, batch_size=uint16(2)
        )
        # A full batch and a remainder are claimed; the record without metadata stays unspent.
        await confirm_auto_claim([2, 1])
        await check_unspent(1)
        remaining = await store.get_coin_record(bad_coin.name())
        assert remaining is not None and not remaining.spent

        # Repairing it leaves just one eligible coin, less than a full batch.
        await store.add_coin_record(record)
        await confirm_auto_claim([1])
        await check_unspent(0)

    @pytest.mark.parametrize(
        "wallet_environments",
        [{"num_environments": 2, "blocks_needed": [1, 1], "reuse_puzhash": True}],
        indirect=True,
    )
    @pytest.mark.limit_consensus_modes(reason="irrelevant")
    @pytest.mark.anyio
    async def test_wallet_clawback_sender_reclaims(self, wallet_environments: WalletTestFramework) -> None:
        sender, recipient = wallet_environments.environments
        tx_amount = 500
        async with recipient.wallet_state_manager.new_action_scope(wallet_environments.tx_config, push=True) as scope:
            recipient_ph = await scope.get_puzzle_hash(recipient.wallet_state_manager)

        [tx] = await run_send_cmd(
            wallet_environments,
            sender,
            amount=uint64(tx_amount),
            puzzle_hash=recipient_ph,
            clawback_time=500,
            memo="Test",
        )
        await wallet_environments.process_pending_states([outgoing_xch_with_change(tx_amount), WalletStateTransition()])

        [clawback_coin] = [coin for coin in tx.additions if coin.amount == tx_amount]
        coin_id = clawback_coin.name()
        for env in (sender, recipient):
            await time_out_assert(
                20, env.wallet_state_manager.coin_store.count_small_unspent, 1, 1000, CoinType.CLAWBACK
            )
        txs_response = await sender.rpc_client.get_transactions(
            GetTransactions(
                wallet_id=sender.xch_wallet.id(),
                type_filter=TransactionTypeFilter.include([TransactionType.INCOMING_CLAWBACK_SEND]),
            ),
        )
        [pending] = txs_response.transactions
        assert not pending.confirmed
        assert pending.metadata is not None
        assert pending.metadata.content["recipient_puzzle_hash"] == f"0x{recipient_ph.hex()}"
        assert pending.metadata.coin_id == coin_id
        response = await sender.rpc_client.get_coin_records(
            GetCoinRecords(wallet_id=sender.xch_wallet.id(), coin_type=uint8(CoinType.CLAWBACK.value))
        )
        assert [record.id for record in response.coin_records] == [coin_id]
        assert coin_id in await recipient.wallet_state_manager.interested_store.get_interested_coin_ids()

        test_fee = 10
        clawback_transactions = await run_clawback_cmd(
            wallet_environments,
            sender,
            coin_ids=[coin_id],
            fee=uint64(test_fee),
        )
        assert len(clawback_transactions) == 1
        duplicate = await sender.rpc_client.spend_clawback_coins(
            SpendClawbackCoins(coin_ids=[coin_id], fee=uint64(test_fee), push=True),
            wallet_environments.tx_config,
        )
        assert duplicate.transaction_ids == []

        await wallet_environments.process_pending_states(
            [
                WalletStateTransition(
                    pre_block_balance_updates={
                        1: {
                            "unconfirmed_wallet_balance": tx_amount - test_fee,
                            "<=#spendable_balance": -1,
                            "<=#max_send_amount": -1,
                            ">=#pending_change": 1,
                            "pending_coin_removal_count": 2,  # 1 for fee, one for clawback
                        }
                    },
                    post_block_balance_updates={
                        1: {
                            "confirmed_wallet_balance": tx_amount - test_fee,
                            ">=#spendable_balance": 1,
                            ">=#max_send_amount": 1,
                            "<=#pending_change": -1,
                            "unspent_coin_count": 1,
                            "pending_coin_removal_count": -2,
                        }
                    },
                ),
                WalletStateTransition(),
            ]
        )

        for env in (sender, recipient):
            await time_out_assert(
                20, env.wallet_state_manager.coin_store.count_small_unspent, 0, 1000, CoinType.CLAWBACK
            )
        txs_response = await sender.rpc_client.get_transactions(
            GetTransactions(
                wallet_id=sender.xch_wallet.id(),
                type_filter=TransactionTypeFilter.include(
                    [TransactionType.INCOMING_CLAWBACK_SEND, TransactionType.OUTGOING_CLAWBACK]
                ),
            ),
        )
        assert len(txs_response.transactions) == 2
        assert all(tx.confirmed for tx in txs_response.transactions)

        txs_response = await recipient.rpc_client.get_transactions(
            GetTransactions(
                wallet_id=recipient.xch_wallet.id(),
                type_filter=TransactionTypeFilter.include(
                    [TransactionType.INCOMING_CLAWBACK_RECEIVE, TransactionType.OUTGOING_CLAWBACK]
                ),
            ),
        )
        assert len(txs_response.transactions) == 1
        assert txs_response.transactions[0].confirmed
        assert coin_id not in await recipient.wallet_state_manager.interested_store.get_interested_coin_ids()

    @pytest.mark.parametrize(
        "wallet_environments",
        [{"num_environments": 1, "blocks_needed": [1], "reuse_puzhash": True}],
        indirect=True,
    )
    @pytest.mark.limit_consensus_modes(reason="irrelevant")
    @pytest.mark.anyio
    async def test_wallet_clawback_sent_self(self, wallet_environments: WalletTestFramework) -> None:
        env = wallet_environments.environments[0]
        wsm = env.wallet_state_manager
        wallet = env.xch_wallet

        tx_amount = 500
        # Transfer to normal wallet
        async with wallet.wallet_state_manager.new_action_scope(DEFAULT_TX_CONFIG, push=True) as action_scope:
            normal_puzhash = await action_scope.get_puzzle_hash(wallet.wallet_state_manager)

        [tx] = await run_send_cmd(
            wallet_environments,
            env,
            amount=uint64(tx_amount),
            puzzle_hash=normal_puzhash,
            clawback_time=5,
            memo="Test",
        )

        await wallet_environments.process_pending_states(
            [
                WalletStateTransition(
                    pre_block_balance_updates={
                        1: {
                            "unconfirmed_wallet_balance": -1 * tx_amount,
                            "<=#spendable_balance": -1 * tx_amount,
                            "<=#max_send_amount": -1 * tx_amount,
                            ">=#pending_change": 1,  # any amount increase
                            "pending_coin_removal_count": 1,
                        }
                    },
                    post_block_balance_updates={
                        1: {
                            "confirmed_wallet_balance": -1 * tx_amount,
                            ">=#spendable_balance": 1,  # any amount increase
                            ">=#max_send_amount": 1,  # any amount increase
                            "<=#pending_change": -1,  # any amount decrease
                            "pending_coin_removal_count": -1,
                        }
                    },
                ),
                WalletStateTransition(
                    pre_block_balance_updates={},
                    post_block_balance_updates={},
                ),
            ]
        )

        # Check merkle coins
        await time_out_assert(20, wsm.coin_store.count_small_unspent, 1, 1000, CoinType.CLAWBACK)
        # Claim merkle coin
        merkle_coin = tx.additions[0] if tx.additions[0].amount == tx_amount else tx.additions[1]
        test_fee = 10
        clawback_transactions = await run_clawback_cmd(
            wallet_environments,
            env,
            coin_ids=[merkle_coin.name()],
            fee=uint64(test_fee),
        )
        assert len(clawback_transactions) == 1
        # Wait mempool update
        await wallet_environments.process_pending_states(
            [
                WalletStateTransition(
                    pre_block_balance_updates={
                        1: {
                            "unconfirmed_wallet_balance": tx_amount - test_fee,
                            "<=#spendable_balance": -1,
                            "<=#max_send_amount": -1,
                            ">=#pending_change": 1,
                            "pending_coin_removal_count": 2,  # 1 for fee, one for clawback
                        }
                    },
                    post_block_balance_updates={
                        1: {
                            "confirmed_wallet_balance": tx_amount - test_fee,
                            ">=#spendable_balance": 1,
                            ">=#max_send_amount": 1,
                            "<=#pending_change": -1,
                            "unspent_coin_count": 1,
                            "pending_coin_removal_count": -2,
                        }
                    },
                ),
                WalletStateTransition(
                    pre_block_balance_updates={},
                    post_block_balance_updates={},
                ),
            ]
        )
        await time_out_assert(20, wsm.coin_store.count_small_unspent, 0, 1000, CoinType.CLAWBACK)

        txs_response = await env.rpc_client.get_transactions(
            GetTransactions(
                wallet_id=env.xch_wallet.id(),
                type_filter=TransactionTypeFilter(
                    values=[
                        uint8(TransactionType.INCOMING_CLAWBACK_SEND.value),
                        uint8(TransactionType.OUTGOING_CLAWBACK.value),
                    ],
                    mode=uint8(1),
                ),
            ),
        )
        assert len(txs_response.transactions) == 2
        assert txs_response.transactions[0].confirmed
        assert txs_response.transactions[1].confirmed
        assert txs_response.transactions[0].memos != txs_response.transactions[1].memos
        assert b"Test" in next(iter(txs_response.transactions[0].memos.values()))

    @pytest.mark.parametrize(
        "wallet_environments",
        [{"num_environments": 2, "blocks_needed": [2, 1], "reuse_puzhash": True}],
        indirect=True,
    )
    @pytest.mark.limit_consensus_modes(reason="irrelevant")
    @pytest.mark.anyio
    async def test_wallet_clawback_claim_manual(self, wallet_environments: WalletTestFramework) -> None:
        sender, recipient = wallet_environments.environments
        async with recipient.wallet_state_manager.new_action_scope(wallet_environments.tx_config, push=True) as scope:
            recipient_ph = await scope.get_puzzle_hash(recipient.wallet_state_manager)
        amounts = [500, 600, 700]
        total_tx_amount = sum(amounts)
        coin_ids = []
        for amount in amounts:
            [tx] = await run_send_cmd(
                wallet_environments, sender, amount=uint64(amount), puzzle_hash=recipient_ph, clawback_time=5
            )
            [clawback_coin] = [coin for coin in tx.additions if coin.amount == amount]
            coin_ids.append(clawback_coin.name())
        await wallet_environments.process_pending_states(
            [outgoing_xch_with_change(total_tx_amount, inputs=3, change_coins=3), WalletStateTransition()]
        )
        for env in (sender, recipient):
            await time_out_assert(
                20, env.wallet_state_manager.coin_store.count_small_unspent, 3, 1000, CoinType.CLAWBACK
            )

        # Once the coins are mature, reject invalid records, then claim the repaired coin on its own
        # without a fee and the other two in one fee-paying batch.
        await wallet_environments.process_pending_states([WalletStateTransition(), WalletStateTransition()])
        await check_invalid_clawback_claims(wallet_environments, recipient, coin_ids[0])
        [single] = await run_clawback_cmd(wallet_environments, recipient, coin_ids=coin_ids[:1])
        assert [coin.name() for coin in single.removals] == coin_ids[:1]
        test_fee = 10
        [batch] = await run_clawback_cmd(wallet_environments, recipient, coin_ids=coin_ids[1:], fee=uint64(test_fee))
        assert batch.spend_bundle is not None
        assert set(coin_ids[1:]) <= {coin.name() for coin in batch.spend_bundle.removals()}
        assert estimate_fees(batch.spend_bundle) == test_fee

        await wallet_environments.process_pending_states(
            [
                WalletStateTransition(),
                WalletStateTransition(
                    pre_block_balance_updates={
                        1: {
                            "unconfirmed_wallet_balance": total_tx_amount - test_fee,
                            "<=#spendable_balance": -1 * total_tx_amount,
                            "<=#max_send_amount": -1 * total_tx_amount,
                            ">=#pending_change": 1,  # any amount increase
                            "pending_coin_removal_count": 4,  # one fee coin and three clawbacks
                        }
                    },
                    post_block_balance_updates={
                        1: {
                            "confirmed_wallet_balance": total_tx_amount - test_fee,
                            ">=#spendable_balance": 1,  # any amount increase
                            ">=#max_send_amount": 1,  # any amount increase
                            "<=#pending_change": -1,  # any amount decrease
                            "unspent_coin_count": 3,
                            "pending_coin_removal_count": -4,
                        }
                    },
                ),
            ]
        )

        for env in (sender, recipient):
            await time_out_assert(
                20, env.wallet_state_manager.coin_store.count_small_unspent, 0, 1000, CoinType.CLAWBACK
            )
        already_claimed = await recipient.rpc_client.spend_clawback_coins(
            SpendClawbackCoins(coin_ids=coin_ids), tx_config=wallet_environments.tx_config
        )
        assert already_claimed.transaction_ids == []
        txs_response = await sender.rpc_client.get_transactions(
            GetTransactions(
                wallet_id=sender.xch_wallet.id(),
                type_filter=TransactionTypeFilter.include([TransactionType.INCOMING_CLAWBACK_SEND]),
            ),
        )
        assert {tx.name for tx in txs_response.transactions} == set(coin_ids)
        assert all(tx.confirmed for tx in txs_response.transactions)

    @pytest.mark.parametrize(
        "wallet_environments",
        [{"num_environments": 2, "blocks_needed": [1, 1], "reuse_puzhash": False}],
        indirect=True,
    )
    @pytest.mark.limit_consensus_modes(reason="irrelevant")
    @pytest.mark.anyio
    async def test_clawback_resync(self, self_hostname: str, wallet_environments: WalletTestFramework) -> None:
        full_node_api = wallet_environments.full_node
        env_1 = wallet_environments.environments[0]
        env_2 = wallet_environments.environments[1]
        wsm_1 = env_1.wallet_state_manager
        wsm_2 = env_2.wallet_state_manager
        wallet_1 = env_1.xch_wallet
        wallet_2 = env_2.xch_wallet

        async with wallet_1.wallet_state_manager.new_action_scope(DEFAULT_TX_CONFIG, push=True) as action_scope:
            wallet_1_puzhash = await action_scope.get_puzzle_hash(wallet_1.wallet_state_manager)
        async with wallet_2.wallet_state_manager.new_action_scope(DEFAULT_TX_CONFIG, push=True) as action_scope:
            wallet_2_puzhash = await action_scope.get_puzzle_hash(wallet_2.wallet_state_manager)

        tx_amount = 500
        # Transfer to normal wallet
        [tx1] = await run_send_cmd(
            wallet_environments,
            env_1,
            amount=uint64(tx_amount),
            puzzle_hash=wallet_2_puzhash,
            clawback_time=5,
        )

        clawback_coin_id_1 = tx1.additions[0].name()
        assert tx1.spend_bundle is not None

        await wallet_environments.process_pending_states(
            [
                WalletStateTransition(
                    pre_block_balance_updates={
                        1: {
                            "unconfirmed_wallet_balance": -1 * tx_amount,
                            "<=#spendable_balance": -1 * tx_amount,
                            "<=#max_send_amount": -1 * tx_amount,
                            ">=#pending_change": 1,  # any amount increase
                            "pending_coin_removal_count": 1,
                        }
                    },
                    post_block_balance_updates={
                        1: {
                            "confirmed_wallet_balance": -1 * tx_amount,
                            ">=#spendable_balance": 1,  # any amount increase
                            ">=#max_send_amount": 1,  # any amount increase
                            "<=#pending_change": -1,  # any amount decrease
                            "pending_coin_removal_count": -1,
                        }
                    },
                ),
                WalletStateTransition(
                    pre_block_balance_updates={},
                    post_block_balance_updates={},
                ),
            ]
        )

        # Check merkle coins
        await time_out_assert(20, wsm_1.coin_store.count_small_unspent, 1, 1000, CoinType.CLAWBACK)
        await time_out_assert(20, wsm_2.coin_store.count_small_unspent, 1, 1000, CoinType.CLAWBACK)

        tx_amount2 = 700
        [tx2] = await run_send_cmd(
            wallet_environments,
            env_1,
            amount=uint64(tx_amount2),
            puzzle_hash=wallet_1_puzhash,
            clawback_time=5,
        )
        clawback_coin_id_2 = tx2.additions[0].name()
        assert tx2.spend_bundle is not None

        await wallet_environments.process_pending_states(
            [
                WalletStateTransition(
                    pre_block_balance_updates={
                        1: {
                            "unconfirmed_wallet_balance": -1 * tx_amount2,
                            "<=#spendable_balance": -1 * tx_amount2,
                            "<=#max_send_amount": -1 * tx_amount2,
                            ">=#pending_change": 1,  # any amount increase
                            "pending_coin_removal_count": 1,
                        }
                    },
                    post_block_balance_updates={
                        1: {
                            "confirmed_wallet_balance": -1 * tx_amount2,
                            ">=#spendable_balance": 1,  # any amount increase
                            ">=#max_send_amount": 1,  # any amount increase
                            "<=#pending_change": -1,  # any amount decrease
                            "pending_coin_removal_count": -1,
                        }
                    },
                ),
                WalletStateTransition(
                    pre_block_balance_updates={},
                    post_block_balance_updates={},
                ),
            ]
        )

        # Check merkle coins
        await time_out_assert(20, wsm_1.coin_store.count_small_unspent, 2, 1000, CoinType.CLAWBACK)
        await time_out_assert(20, wsm_2.coin_store.count_small_unspent, 1, 1000, CoinType.CLAWBACK)
        # clawback merkle coin
        assert len(await run_clawback_cmd(wallet_environments, env_1, coin_ids=[clawback_coin_id_1])) == 1
        assert len(await run_clawback_cmd(wallet_environments, env_1, coin_ids=[clawback_coin_id_2])) == 1

        await wallet_environments.process_pending_states(
            [
                WalletStateTransition(
                    pre_block_balance_updates={
                        1: {
                            "unconfirmed_wallet_balance": tx_amount + tx_amount2,
                            "pending_change": tx_amount + tx_amount2,
                            "pending_coin_removal_count": 2,
                        }
                    },
                    post_block_balance_updates={
                        1: {
                            "confirmed_wallet_balance": tx_amount + tx_amount2,
                            "max_send_amount": tx_amount + tx_amount2,
                            "spendable_balance": tx_amount + tx_amount2,
                            "pending_change": -1 * (tx_amount + tx_amount2),
                            "unspent_coin_count": 2,
                            "pending_coin_removal_count": -2,
                        }
                    },
                ),
                WalletStateTransition(
                    pre_block_balance_updates={},
                    post_block_balance_updates={},
                ),
            ]
        )

        await time_out_assert(20, wsm_1.coin_store.count_small_unspent, 0, 1000, CoinType.CLAWBACK)
        await time_out_assert(20, wsm_2.coin_store.count_small_unspent, 0, 1000, CoinType.CLAWBACK)

        before_txs: dict[str, dict[TransactionType, int]] = {"sender": {}, "recipient": {}}
        before_txs["sender"][
            TransactionType.INCOMING_CLAWBACK_SEND
        ] = await wsm_1.tx_store.get_transaction_count_for_wallet(
            1, type_filter=TransactionTypeFilter.include([TransactionType.INCOMING_CLAWBACK_SEND])
        )
        before_txs["sender"][TransactionType.OUTGOING_CLAWBACK] = await wsm_1.tx_store.get_transaction_count_for_wallet(
            1, type_filter=TransactionTypeFilter.include([TransactionType.OUTGOING_CLAWBACK])
        )
        before_txs["sender"][TransactionType.OUTGOING_TX] = await wsm_1.tx_store.get_transaction_count_for_wallet(
            1, type_filter=TransactionTypeFilter.include([TransactionType.OUTGOING_TX])
        )
        before_txs["sender"][TransactionType.INCOMING_TX] = await wsm_1.tx_store.get_transaction_count_for_wallet(
            1, type_filter=TransactionTypeFilter.include([TransactionType.INCOMING_TX])
        )
        before_txs["sender"][TransactionType.COINBASE_REWARD] = await wsm_1.tx_store.get_transaction_count_for_wallet(
            1, type_filter=TransactionTypeFilter.include([TransactionType.COINBASE_REWARD])
        )
        before_txs["recipient"][
            TransactionType.INCOMING_CLAWBACK_RECEIVE
        ] = await wsm_2.tx_store.get_transaction_count_for_wallet(
            1, type_filter=TransactionTypeFilter.include([TransactionType.INCOMING_CLAWBACK_RECEIVE])
        )
        # Resync start
        env_1.node._close()
        await env_1.node._await_closed()
        env_2.node._close()
        await env_2.node._await_closed()
        env_1.node.config["database_path"] = "wallet/db/blockchain_wallet_v2_test1_CHALLENGE_KEY.sqlite"
        env_2.node.config["database_path"] = "wallet/db/blockchain_wallet_v2_test2_CHALLENGE_KEY.sqlite"

        # use second node to start the same wallet, reusing config and db
        await env_1.node._start()
        await env_1.peer_server.start_client(PeerInfo(self_hostname, full_node_api.full_node.server.get_port()), None)
        await env_2.node._start()
        await env_2.peer_server.start_client(PeerInfo(self_hostname, full_node_api.full_node.server.get_port()), None)

        await wallet_environments.process_pending_states(
            [
                WalletStateTransition(),
                WalletStateTransition(),
            ]
        )

        wsm_1 = env_1.node.wallet_state_manager
        wsm_2 = env_2.node.wallet_state_manager

        after_txs: dict[str, dict[TransactionType, int]] = {"sender": {}, "recipient": {}}
        after_txs["sender"][
            TransactionType.INCOMING_CLAWBACK_SEND
        ] = await wsm_1.tx_store.get_transaction_count_for_wallet(
            1, type_filter=TransactionTypeFilter.include([TransactionType.INCOMING_CLAWBACK_SEND])
        )
        after_txs["sender"][TransactionType.OUTGOING_CLAWBACK] = await wsm_1.tx_store.get_transaction_count_for_wallet(
            1, type_filter=TransactionTypeFilter.include([TransactionType.OUTGOING_CLAWBACK])
        )
        after_txs["sender"][TransactionType.OUTGOING_TX] = await wsm_1.tx_store.get_transaction_count_for_wallet(
            1, type_filter=TransactionTypeFilter.include([TransactionType.OUTGOING_TX])
        )
        after_txs["sender"][TransactionType.INCOMING_TX] = await wsm_1.tx_store.get_transaction_count_for_wallet(
            1, type_filter=TransactionTypeFilter.include([TransactionType.INCOMING_TX])
        )
        after_txs["sender"][TransactionType.COINBASE_REWARD] = await wsm_1.tx_store.get_transaction_count_for_wallet(
            1, type_filter=TransactionTypeFilter.include([TransactionType.COINBASE_REWARD])
        )
        after_txs["recipient"][
            TransactionType.INCOMING_CLAWBACK_RECEIVE
        ] = await wsm_2.tx_store.get_transaction_count_for_wallet(
            1, type_filter=TransactionTypeFilter.include([TransactionType.INCOMING_CLAWBACK_RECEIVE])
        )
        # Check clawback
        clawback_tx_1 = await wsm_1.tx_store.get_transaction_record(clawback_coin_id_1)
        clawback_tx_2 = await wsm_1.tx_store.get_transaction_record(clawback_coin_id_2)
        assert clawback_tx_1 is not None
        assert clawback_tx_1.confirmed
        assert clawback_tx_2 is not None
        assert clawback_tx_2.confirmed
        outgoing_clawback_txs = await wsm_1.tx_store.get_transactions_between(
            1, 0, 100, type_filter=TransactionTypeFilter.include([TransactionType.OUTGOING_CLAWBACK])
        )
        assert len(outgoing_clawback_txs) == 2
        assert outgoing_clawback_txs[0].confirmed
        assert outgoing_clawback_txs[1].confirmed

        # transactions should be the same

        assert (
            before_txs["sender"][TransactionType.OUTGOING_CLAWBACK]
            == after_txs["sender"][TransactionType.OUTGOING_CLAWBACK]
        )
        assert before_txs["sender"] == after_txs["sender"]
        assert before_txs["recipient"] == after_txs["recipient"]

    @pytest.mark.parametrize(
        "wallet_environments",
        [{"num_environments": 1, "blocks_needed": [3]}],
        indirect=True,
    )
    @pytest.mark.limit_consensus_modes(reason="irrelevant")
    @pytest.mark.anyio
    async def test_wallet_coinbase_reorg(self, wallet_environments: WalletTestFramework) -> None:
        full_node_api = wallet_environments.full_node
        env = wallet_environments.environments[0]
        wallet = env.xch_wallet

        async def reward_ids(expected_blocks: int) -> set[bytes32]:
            txs = await env.wallet_state_manager.get_all_transactions(wallet.id())
            assert len(txs) == 2 * expected_blocks
            assert sum(tx.type == TransactionType.COINBASE_REWARD.value for tx in txs) == expected_blocks
            assert sum(tx.type == TransactionType.FEE_REWARD.value for tx in txs) == expected_blocks
            return {tx.name for tx in txs}

        permanent_rewards = await reward_ids(3)
        peak = full_node_api.full_node.blockchain.get_peak()
        assert peak is not None
        permanent_height = peak.height  # The height of the blocks we will not reorg

        extra_blocks = 2
        await full_node_api.farm_blocks_to_wallet(count=extra_blocks, wallet=wallet)
        await full_node_api.wait_for_wallet_synced(wallet_node=env.node, timeout=5)
        assert permanent_rewards < await reward_ids(3 + extra_blocks)
        await env.change_balances(
            {
                1: {
                    "confirmed_wallet_balance": 2_000_000_000_000 * extra_blocks,
                    "unconfirmed_wallet_balance": 2_000_000_000_000 * extra_blocks,
                    "max_send_amount": 2_000_000_000_000 * extra_blocks,
                    "spendable_balance": 2_000_000_000_000 * extra_blocks,
                    "unspent_coin_count": 4,
                }
            }
        )
        await env.check_balances()

        await full_node_api.reorg_from_index_to_new_index(
            ReorgProtocol(
                uint32(permanent_height), uint32(permanent_height + extra_blocks + 6), bytes32(32 * b"0"), None
            )
        )

        await full_node_api.wait_for_wallet_synced(wallet_node=env.node, timeout=5)
        assert await reward_ids(3) == permanent_rewards

        await env.change_balances(
            {
                1: {
                    "confirmed_wallet_balance": -2_000_000_000_000 * extra_blocks,
                    "unconfirmed_wallet_balance": -2_000_000_000_000 * extra_blocks,
                    "max_send_amount": -2_000_000_000_000 * extra_blocks,
                    "spendable_balance": -2_000_000_000_000 * extra_blocks,
                    "unspent_coin_count": -4,
                }
            }
        )
        await env.check_balances()

    @pytest.mark.parametrize("trusted", [True, False])
    @pytest.mark.limit_consensus_modes(allowed=[ConsensusMode.HARD_FORK_2_0])
    @pytest.mark.anyio
    async def test_wallet_send_to_three_peers(
        self,
        three_sim_two_wallets: tuple[list[FullNodeSimulator], list[tuple[WalletNode, ChiaServer]], BlockTools],
        trusted: bool,
        self_hostname: str,
    ) -> None:
        num_blocks = 10
        full_nodes, wallets, _ = three_sim_two_wallets

        wallet_0, wallet_server_0 = wallets[0]

        full_node_api_0 = full_nodes[0]
        full_node_api_1 = full_nodes[1]
        full_node_api_2 = full_nodes[2]

        full_node_0 = full_node_api_0.full_node
        full_node_1 = full_node_api_1.full_node
        full_node_2 = full_node_api_2.full_node

        server_0 = full_node_0.server
        server_1 = full_node_1.server
        server_2 = full_node_2.server

        if trusted:
            wallet_0.config["trusted_peers"] = {
                server_0.node_id.hex(): server_0.node_id.hex(),
                server_1.node_id.hex(): server_1.node_id.hex(),
                server_2.node_id.hex(): server_2.node_id.hex(),
            }

        else:
            wallet_0.config["trusted_peers"] = {}

        # wallet0 <-> sever0
        await wallet_server_0.start_client(PeerInfo(self_hostname, server_0.get_port()), None)

        await full_node_api_0.farm_blocks_to_wallet(count=num_blocks, wallet=wallet_0.wallet_state_manager.main_wallet)

        all_blocks = await full_node_api_0.get_all_full_blocks()

        for block in all_blocks:
            await full_node_1.add_block(block)
            await full_node_2.add_block(block)

        async with wallet_0.wallet_state_manager.new_action_scope(DEFAULT_TX_CONFIG, push=True) as action_scope:
            await wallet_0.wallet_state_manager.main_wallet.generate_signed_transaction(
                [uint64(10)],
                [bytes32(32 * b"0")],
                action_scope,
                uint64(0),
            )
        await full_node_api_0.wait_transaction_records_entered_mempool(records=action_scope.side_effects.transactions)

        # wallet0 <-> sever1
        await wallet_server_0.start_client(PeerInfo(self_hostname, server_1.get_port()), wallet_0.on_connect)
        await full_node_api_1.wait_transaction_records_entered_mempool(records=action_scope.side_effects.transactions)

        # wallet0 <-> sever2
        await wallet_server_0.start_client(PeerInfo(self_hostname, server_2.get_port()), wallet_0.on_connect)
        await full_node_api_2.wait_transaction_records_entered_mempool(records=action_scope.side_effects.transactions)

    @pytest.mark.parametrize(
        "wallet_environments",
        [{"num_environments": 2, "blocks_needed": [1, 0]}],
        indirect=True,
    )
    @pytest.mark.limit_consensus_modes(reason="irrelevant")
    @pytest.mark.anyio
    async def test_wallet_transaction_round_trip(self, wallet_environments: WalletTestFramework) -> None:
        sender, recipient = wallet_environments.environments
        tx_config = wallet_environments.tx_config
        # The unfunded recipient needs a first address, even when change addresses are reused.
        async with recipient.wallet_state_manager.new_action_scope(DEFAULT_TX_CONFIG, push=True) as scope:
            recipient_ph = await scope.get_puzzle_hash(recipient.wallet_state_manager)

        # The fee puts the debit just over one pool reward, forcing a two-input spend.
        amount = uint64(1_750_000_000_000)
        fee = uint64(10)
        async with sender.wallet_state_manager.new_action_scope(tx_config, push=True) as scope:
            await sender.xch_wallet.generate_signed_transaction(
                [amount], [recipient_ph], scope, fee, memos=[[recipient_ph]]
            )
        [outbound] = scope.side_effects.transactions
        assert outbound.spend_bundle is not None
        assert estimate_fees(outbound.spend_bundle) == fee
        [payment] = [coin for coin in outbound.additions if coin.puzzle_hash == recipient_ph]
        assert payment.amount == amount
        sender_memos = await sender.rpc_client.get_transaction_memo(GetTransactionMemo(transaction_id=outbound.name))
        assert sender_memos.memo_dict == {payment.name(): [recipient_ph]}
        await wallet_environments.process_pending_states(
            [outgoing_xch_with_change(amount + fee, inputs=2), incoming_xch(amount)]
        )
        recipient_memos = await recipient.rpc_client.get_transaction_memo(
            GetTransactionMemo(transaction_id=payment.name())
        )
        assert recipient_memos.memo_dict == sender_memos.memo_dict

        # Spend that very coin back to the sender, this time with a fee but without a memo.
        async with sender.wallet_state_manager.new_action_scope(tx_config, push=True) as scope:
            sender_ph = await scope.get_puzzle_hash(sender.wallet_state_manager)
        return_amount = uint64(50)
        async with recipient.wallet_state_manager.new_action_scope(tx_config, push=True) as scope:
            await recipient.xch_wallet.generate_signed_transaction([return_amount], [sender_ph], scope, fee)
        [returned] = scope.side_effects.transactions
        assert returned.spend_bundle is not None
        [spend] = returned.spend_bundle.coin_spends
        assert spend.coin == payment
        assert estimate_fees(returned.spend_bundle) == fee
        [change] = [coin for coin in returned.additions if coin.puzzle_hash != sender_ph]
        assert (change.puzzle_hash == payment.puzzle_hash) == tx_config.reuse_puzhash
        await recipient.wallet_state_manager.add_pending_transactions([returned])
        await wallet_environments.process_pending_states(
            [incoming_xch(return_amount), outgoing_xch_with_change(return_amount + fee)]
        )

        # Finally spend the change through the CLI, without a fee, to an external address.
        [external] = await run_send_cmd(wallet_environments, recipient, amount=uint64(10), puzzle_hash=bytes32.zeros)
        assert external.spend_bundle is not None
        assert external.removals == [change]
        assert estimate_fees(external.spend_bundle) == 0
        await wallet_environments.process_pending_states([WalletStateTransition(), outgoing_xch_with_change(10)])
        async with recipient.wallet_state_manager.new_action_scope(tx_config, push=False) as scope:
            [selected] = await recipient.xch_wallet.select_coins(uint64(0), scope)
        assert await recipient.xch_wallet.match_hinted_coin(selected, selected.puzzle_hash)

    @pytest.mark.parametrize(
        "wallet_environments",
        [{"num_environments": 1, "blocks_needed": [1], "trusted": True, "reuse_puzhash": True}],
        indirect=True,
    )
    @pytest.mark.limit_consensus_modes(reason="irrelevant")
    @pytest.mark.anyio
    async def test_wallet_create_hit_max_send_amount(self, wallet_environments: WalletTestFramework) -> None:
        env = wallet_environments.environments[0]
        wallet = env.xch_wallet

        async with wallet.wallet_state_manager.new_action_scope(DEFAULT_TX_CONFIG, push=True) as action_scope:
            ph = await action_scope.get_puzzle_hash(wallet.wallet_state_manager)
            await wallet.generate_signed_transaction(
                [uint64(1)] + [uint64(1000000000 + i) for i in range(int(wallet.max_send_quantity) + 1)],
                [ph] * (wallet.max_send_quantity + 2),
                action_scope,
                uint64(0),
            )

        await wallet_environments.process_pending_states(
            [
                WalletStateTransition(
                    pre_block_balance_updates={
                        1: {
                            # tx sent to ourselves
                            "unconfirmed_wallet_balance": 0,
                            "<=#spendable_balance": 0,
                            "<=#max_send_amount": 0,
                            ">=#pending_change": 1,  # any amount increase
                            "pending_coin_removal_count": 1,
                        }
                    },
                    post_block_balance_updates={
                        1: {
                            "confirmed_wallet_balance": 0,
                            ">=#spendable_balance": 1,  # any amount increase
                            ">=#max_send_amount": 1,  # any amount increase
                            "<=#pending_change": -1,  # any amount decrease
                            "pending_coin_removal_count": -1,
                            "unspent_coin_count": wallet.max_send_quantity + 2,
                        }
                    },
                ),
            ]
        )

        max_sent_amount = await wallet.get_max_send_amount()
        assert max_sent_amount < (await wallet.get_spendable_balance())

        # 1) Generate transaction that is under the limit
        async with wallet.wallet_state_manager.new_action_scope(DEFAULT_TX_CONFIG, push=False) as action_scope:
            await wallet.generate_signed_transaction(
                [uint64(max_sent_amount - 1)],
                [ph],
                action_scope,
                uint64(0),
            )

        assert action_scope.side_effects.transactions[0].amount == uint64(max_sent_amount - 1)

        # 2) Generate transaction that is equal to limit
        async with wallet.wallet_state_manager.new_action_scope(DEFAULT_TX_CONFIG, push=False) as action_scope:
            await wallet.generate_signed_transaction(
                [uint64(max_sent_amount)],
                [ph],
                action_scope,
                uint64(0),
            )

        assert action_scope.side_effects.transactions[0].amount == uint64(max_sent_amount)

        # 3) Generate transaction that is greater than limit
        with pytest.raises(
            ValueError,
            match=f"Transaction for {max_sent_amount + 1} is greater than max spendable balance in a block of "
            f"{max_sent_amount}. There may be other transactions pending or our minimum coin amount is too high.",
        ):
            async with wallet.wallet_state_manager.new_action_scope(DEFAULT_TX_CONFIG, push=False) as action_scope:
                await wallet.generate_signed_transaction(
                    [uint64(max_sent_amount + 1)],
                    [ph],
                    action_scope,
                    uint64(0),
                )

    @pytest.mark.parametrize(
        "wallet_environments",
        [{"num_environments": 1, "blocks_needed": [2], "trusted": True, "reuse_puzhash": True}],
        indirect=True,
    )
    @pytest.mark.limit_consensus_modes(reason="irrelevant")
    @pytest.mark.anyio
    async def test_wallet_prevent_fee_theft(self, wallet_environments: WalletTestFramework) -> None:
        env = wallet_environments.environments[0]
        wallet = env.xch_wallet

        tx_amount = 1_750_000_000_000
        tx_fee = 2_000_000_000_000
        async with wallet.wallet_state_manager.new_action_scope(DEFAULT_TX_CONFIG, push=False) as action_scope:
            await wallet.generate_signed_transaction(
                [uint64(tx_amount)],
                [bytes32.zeros],
                action_scope,
                uint64(tx_fee),
            )
        [tx] = action_scope.side_effects.transactions
        assert tx.spend_bundle is not None

        stolen_cs: CoinSpend | None = None
        # extract coin_spend from generated spend_bundle
        for cs in tx.spend_bundle.coin_spends:
            if compute_additions(cs) == []:
                stolen_cs = cs

        assert stolen_cs is not None

        # get a legit signature
        stolen_sb, _ = await wallet.wallet_state_manager.signer.sign_bundle([stolen_cs])
        stolen_tx = wallet.wallet_state_manager.new_outgoing_transaction(
            wallet_id=wallet.id(),
            puzzle_hash=bytes32.zeros,
            amount=uint64(0),
            fee=uint64(0),
            spend_bundle=stolen_sb,
            additions=[],
            removals=[],
            name=stolen_sb.name(),
        )
        [stolen_tx] = await wallet.wallet_state_manager.add_pending_transactions([stolen_tx])

        async def transaction_has_failed(tx_id: bytes32) -> bool:
            tx = await wallet.wallet_state_manager.tx_store.get_transaction_record(tx_id)
            assert tx is not None
            return any(error_str == Err.ASSERT_ANNOUNCE_CONSUMED_FAILED.name for _, _, error_str in tx.sent_to)

        await time_out_assert(10, transaction_has_failed, True, stolen_tx.name)

    @pytest.mark.parametrize(
        "wallet_environments",
        [{"num_environments": 2, "blocks_needed": [4, 1]}],
        indirect=True,
    )
    @pytest.mark.limit_consensus_modes(reason="irrelevant")
    @pytest.mark.anyio
    async def test_wallet_tx_reorg(self, wallet_environments: WalletTestFramework) -> None:
        full_node_api = wallet_environments.full_node
        env = wallet_environments.environments[0]
        env_2 = wallet_environments.environments[1]
        wsm = env.wallet_state_manager
        wallet = env.xch_wallet
        wallet_2 = env_2.xch_wallet

        # Ensure that we use a coin that we will not reorg out
        tx_amount = 1000
        async with wallet.wallet_state_manager.new_action_scope(
            wallet_environments.tx_config, push=False
        ) as action_scope:
            coins = await wallet.select_coins(amount=uint64(tx_amount), action_scope=action_scope)
        coin = next(iter(coins))

        reorg_height = full_node_api.full_node.blockchain.get_peak_height()
        assert reorg_height is not None
        await full_node_api.farm_blocks_to_puzzlehash(count=3)

        async with wallet_2.wallet_state_manager.new_action_scope(
            wallet_environments.tx_config, push=True
        ) as action_scope:
            wallet_2_ph = await action_scope.get_puzzle_hash(wallet_2.wallet_state_manager)
        async with wallet.wallet_state_manager.new_action_scope(DEFAULT_TX_CONFIG, push=True) as action_scope:
            await wallet.generate_signed_transaction([uint64(tx_amount)], [wallet_2_ph], action_scope, coins={coin})

        await wallet_environments.process_pending_states(
            [
                WalletStateTransition(
                    pre_block_balance_updates={
                        1: {
                            "unconfirmed_wallet_balance": -1 * tx_amount,
                            "<=#spendable_balance": -1 * tx_amount,
                            "<=#max_send_amount": -1 * tx_amount,
                            ">=#pending_change": 1,  # any amount increase
                            "pending_coin_removal_count": 1,
                        }
                    },
                    post_block_balance_updates={
                        1: {
                            "confirmed_wallet_balance": -1 * tx_amount,
                            ">=#spendable_balance": 1,  # any amount increase
                            ">=#max_send_amount": 1,  # any amount increase
                            "<=#pending_change": -1,  # any amount decrease
                            "pending_coin_removal_count": -1,
                        }
                    },
                ),
                WalletStateTransition(
                    pre_block_balance_updates={},
                    post_block_balance_updates={
                        1: {
                            "confirmed_wallet_balance": tx_amount,
                            "unconfirmed_wallet_balance": tx_amount,
                            "spendable_balance": tx_amount,
                            "max_send_amount": tx_amount,
                            "unspent_coin_count": 1,
                        }
                    },
                ),
            ]
        )

        peak = full_node_api.full_node.blockchain.get_peak()
        assert peak is not None
        peak_height = peak.height
        assert peak_height is not None

        target_height_after_reorg = peak_height + 3
        # Perform a reorg, which will revert the transaction in the full node and wallet, and cause wallet to resubmit
        await full_node_api.reorg_from_index_to_new_index(
            ReorgProtocol(uint32(reorg_height - 1), uint32(target_height_after_reorg), bytes32(32 * b"0"), None)
        )

        await time_out_assert(20, full_node_api.full_node.blockchain.get_peak_height, target_height_after_reorg)

        await wallet_environments.process_pending_states(
            [
                WalletStateTransition(
                    pre_block_balance_updates={
                        1: {
                            "confirmed_wallet_balance": tx_amount,
                            "unconfirmed_wallet_balance": 0,
                            "<=#spendable_balance": -1,  # any amount decrease
                            "<=#max_send_amount": -1,  # any amount decrease
                            ">=#pending_change": 1,  # any amount increase
                            "pending_coin_removal_count": 1,
                        }
                    },
                    post_block_balance_updates={
                        1: {
                            "confirmed_wallet_balance": -1 * tx_amount,
                            ">=#spendable_balance": -1,  # any amount increase
                            ">=#max_send_amount": -1,  # any amount increase
                            "<=#pending_change": -1,  # any amount decrease
                            "pending_coin_removal_count": -1,
                        }
                    },
                ),
                WalletStateTransition(
                    pre_block_balance_updates={
                        1: {
                            "confirmed_wallet_balance": -1 * tx_amount,
                            "unconfirmed_wallet_balance": -1 * tx_amount,
                            "spendable_balance": -1 * tx_amount,
                            "max_send_amount": -1 * tx_amount,
                            "unspent_coin_count": -1,
                        }
                    },
                    post_block_balance_updates={
                        1: {
                            "confirmed_wallet_balance": tx_amount,
                            "unconfirmed_wallet_balance": tx_amount,
                            "spendable_balance": tx_amount,
                            "max_send_amount": tx_amount,
                            "unspent_coin_count": 1,
                        }
                    },
                ),
            ]
        )

        unconfirmed = await wsm.tx_store.get_unconfirmed_for_wallet(int(wallet.id()))
        assert len(unconfirmed) == 0
        [tx] = action_scope.side_effects.transactions
        tx_record = await wsm.tx_store.get_transaction_record(tx.name)
        assert tx_record is not None
        removed = tx_record.removals[0]
        added = tx_record.additions[0]
        added_1 = tx_record.additions[1]
        wallet_coin_record_rem = await wsm.coin_store.get_coin_record(removed.name())
        assert wallet_coin_record_rem is not None
        assert wallet_coin_record_rem.spent

        coin_record_full_node = await full_node_api.full_node.coin_store.get_coin_record(removed.name())
        assert coin_record_full_node is not None
        assert coin_record_full_node.spent
        add_1_coin_record_full_node = await full_node_api.full_node.coin_store.get_coin_record(added.name())
        assert add_1_coin_record_full_node is not None
        assert add_1_coin_record_full_node.confirmed_block_index > 0
        add_2_coin_record_full_node = await full_node_api.full_node.coin_store.get_coin_record(added_1.name())
        assert add_2_coin_record_full_node is not None
        assert add_2_coin_record_full_node.confirmed_block_index > 0

    @pytest.mark.parametrize(
        "wallet_environments",
        [
            {
                "num_environments": 1,
                "blocks_needed": [1],
                "trusted": True,
                "reuse_puzhash": False,
                "config_overrides": {"initial_num_public_keys": 100},
            }
        ],
        indirect=True,
    )
    @pytest.mark.limit_consensus_modes(allowed=[ConsensusMode.HARD_FORK_2_0])
    @pytest.mark.anyio
    async def test_address_sliding_window(self, wallet_environments: WalletTestFramework) -> None:
        full_node_api = wallet_environments.full_node
        env = wallet_environments.environments[0]
        wallet = env.xch_wallet

        peak = full_node_api.full_node.blockchain.get_peak_height()
        assert peak is not None

        puzzle_hashes = []
        for i in range(211):
            pubkey = master_sk_to_wallet_sk(wallet.wallet_state_manager.get_master_private_key(), uint32(i)).get_g1()
            puzzle: Program = wallet.puzzle_for_pk(pubkey)
            puzzle_hash: bytes32 = puzzle.get_tree_hash()
            puzzle_hashes.append(puzzle_hash)

        await full_node_api.farm_blocks_to_puzzlehash(count=1, farm_to=puzzle_hashes[0])
        await full_node_api.farm_blocks_to_puzzlehash(count=1, farm_to=puzzle_hashes[210])
        await full_node_api.farm_blocks_to_puzzlehash(
            count=1,
            farm_to=puzzle_hashes[114],
            guarantee_transaction_blocks=True,
        )

        await full_node_api.wait_for_wallet_synced(env.node, peak_height=uint32(peak + 3))
        await env.change_balances(
            {
                1: {
                    "confirmed_wallet_balance": 2_000_000_000_000,
                    "unconfirmed_wallet_balance": 2_000_000_000_000,
                    "spendable_balance": 2_000_000_000_000,
                    "max_send_amount": 2_000_000_000_000,
                    "unspent_coin_count": 2,
                }
            }
        )

        await full_node_api.farm_blocks_to_puzzlehash(
            count=1,
            farm_to=puzzle_hashes[50],
            guarantee_transaction_blocks=True,
        )
        await full_node_api.farm_blocks_to_puzzlehash(
            count=1,
            guarantee_transaction_blocks=True,
        )

        await full_node_api.wait_for_wallet_synced(env.node, peak_height=uint32(peak + 5))
        await env.change_balances(
            {
                1: {
                    "confirmed_wallet_balance": 6_000_000_000_000,
                    "unconfirmed_wallet_balance": 6_000_000_000_000,
                    "spendable_balance": 6_000_000_000_000,
                    "max_send_amount": 6_000_000_000_000,
                    "unspent_coin_count": 6,
                }
            }
        )

        await full_node_api.farm_blocks_to_puzzlehash(count=1, farm_to=puzzle_hashes[113])
        await full_node_api.farm_blocks_to_puzzlehash(
            count=1,
            farm_to=puzzle_hashes[209],
            guarantee_transaction_blocks=True,
        )
        await full_node_api.farm_blocks_to_puzzlehash(count=1, guarantee_transaction_blocks=True)

        await full_node_api.wait_for_wallet_synced(env.node, peak_height=uint32(peak + 8))
        await env.change_balances(
            {
                1: {
                    "confirmed_wallet_balance": 4_000_000_000_000,
                    "unconfirmed_wallet_balance": 4_000_000_000_000,
                    "spendable_balance": 4_000_000_000_000,
                    "max_send_amount": 4_000_000_000_000,
                    "unspent_coin_count": 4,
                }
            }
        )

    @pytest.mark.parametrize(
        "wallet_environments",
        [{"num_environments": 1, "blocks_needed": [1]}],
        indirect=True,
    )
    @pytest.mark.limit_consensus_modes(reason="irrelevant")
    @pytest.mark.anyio
    async def test_sign_message(
        self, wallet_environments: WalletTestFramework, capsys: pytest.CaptureFixture[str]
    ) -> None:
        env = wallet_environments.environments[0]
        api_0 = env.rpc_api

        # Test general string
        message = "Hello World"

        async with env.wallet_state_manager.new_action_scope(wallet_environments.tx_config, push=True) as action_scope:
            ph = await action_scope.get_puzzle_hash(env.wallet_state_manager)
        address = encode_puzzle_hash(ph, "xch")
        capsys.readouterr()
        await SignMessageCMD(
            rpc_info=wallet_environments.cmd_tx_endpoint_args(env)["rpc_info"],
            address=CliAddress(ph, address, AddressType.XCH),
            hex_message=message,
        ).run()
        output = capsys.readouterr().out
        assert f"Message: {message}" in output
        assert "Public Key:" in output
        assert "Signature:" in output

        pubkey = G1Element.from_bytes(bytes.fromhex(output.split("Public Key:")[1].split("\n")[0].strip()))
        signature = G2Element.from_bytes(bytes.fromhex(output.split("Signature:")[1].split("\n")[0].strip()))
        puzzle: Program = Program.to((CHIP_0002_SIGN_MESSAGE_PREFIX, message))

        assert AugSchemeMPL.verify(
            pubkey,
            puzzle.get_tree_hash(),
            signature,
        )
        # Test hex string
        message = "0123456789ABCDEF"
        response = await api_0.sign_message_by_address(
            SignMessageByAddress(address=address, message=message, is_hex=True)
        )
        puzzle = Program.to((CHIP_0002_SIGN_MESSAGE_PREFIX, bytes.fromhex(message)))

        assert AugSchemeMPL.verify(
            response.pubkey,
            puzzle.get_tree_hash(),
            response.signature,
        )
        # Test informal input
        message = "0123456789ABCDEF"
        response = await api_0.sign_message_by_address(
            SignMessageByAddress(address=address, message=message, is_hex=True, safe_mode=True)
        )
        puzzle = Program.to((CHIP_0002_SIGN_MESSAGE_PREFIX, bytes.fromhex(message)))

        assert AugSchemeMPL.verify(
            response.pubkey,
            puzzle.get_tree_hash(),
            response.signature,
        )
        # Test BLS sign string
        message = "Hello World"
        response = await api_0.sign_message_by_address(
            SignMessageByAddress(address=address, message=message, is_hex=False, safe_mode=False)
        )

        assert AugSchemeMPL.verify(
            response.pubkey,
            bytes(message, "utf-8"),
            response.signature,
        )
        # Test BLS sign hex
        message = "0123456789ABCDEF"
        response = await api_0.sign_message_by_address(
            SignMessageByAddress(address=address, message=message, is_hex=True, safe_mode=False)
        )

        assert AugSchemeMPL.verify(
            response.pubkey,
            hexstr_to_bytes(message),
            response.signature,
        )

    @pytest.mark.parametrize(
        "wallet_environments",
        [{"num_environments": 1, "blocks_needed": [2]}],
        indirect=True,
    )
    @pytest.mark.limit_consensus_modes(reason="irrelevant")
    @pytest.mark.anyio
    async def test_wallet_transaction_options(self, wallet_environments: WalletTestFramework) -> None:
        env = wallet_environments.environments[0]
        wallet = env.xch_wallet

        AMOUNT_TO_SEND = 4000000000000
        async with wallet.wallet_state_manager.new_action_scope(DEFAULT_TX_CONFIG, push=True) as action_scope:
            coins = await wallet.select_coins(uint64(AMOUNT_TO_SEND), action_scope)
            coin_list = list(coins)
            await wallet.generate_signed_transaction(
                [uint64(AMOUNT_TO_SEND)],
                [bytes32.zeros],
                action_scope,
                uint64(0),
                coins=coins,
                origin_id=coin_list[2].name(),
            )
        [tx] = action_scope.side_effects.transactions
        assert tx.spend_bundle is not None
        paid_coin = next(coin for coin in tx.spend_bundle.additions() if coin.amount == AMOUNT_TO_SEND)
        assert paid_coin.parent_coin_info == coin_list[2].name()
        [tx] = await wallet.wallet_state_manager.add_pending_transactions([tx])

        await wallet_environments.process_pending_states(
            [
                WalletStateTransition(
                    pre_block_balance_updates={
                        1: {
                            "unconfirmed_wallet_balance": -1 * AMOUNT_TO_SEND,
                            "spendable_balance": -1 * AMOUNT_TO_SEND,  # used exact amount
                            "max_send_amount": -1 * AMOUNT_TO_SEND,  # used exact amount
                            "pending_change": 0,  # used exact amount
                            "pending_coin_removal_count": len(coins),
                        }
                    },
                    post_block_balance_updates={
                        1: {
                            "confirmed_wallet_balance": -1 * AMOUNT_TO_SEND,
                            "spendable_balance": 0,  # used exact amount
                            "max_send_amount": 0,  # used exact amount
                            "pending_change": 0,  # used exact amount
                            "unspent_coin_count": -len(coins),
                            "pending_coin_removal_count": -len(coins),
                        }
                    },
                )
            ]
        )

    @pytest.mark.parametrize(
        "wallet_environments",
        [{"num_environments": 1, "blocks_needed": [1], "reuse_puzhash": True, "trusted": True}],
        indirect=True,
    )
    @pytest.mark.limit_consensus_modes
    @pytest.mark.anyio
    async def test_wallet_puzzle_hash_commitment(self, wallet_environments: WalletTestFramework) -> None:
        env = wallet_environments.environments[0]
        wallet = env.xch_wallet
        store = env.wallet_state_manager.puzzle_store
        used_before = await store.get_used_count(wallet.id())

        # A dry run may allocate a fresh hash but must leave it available to the next scope.
        async with env.wallet_state_manager.new_action_scope(wallet_environments.tx_config, push=False) as scope:
            uncommitted = await scope.get_puzzle_hash(env.wallet_state_manager, override_reuse_puzhash_with=False)
        assert await store.get_used_count(wallet.id()) == used_before

        # Equal payment and change to the same address would produce duplicate coins.
        # The pushed spend must commit a fresh change hash despite reuse being enabled.
        with wallet_environments.new_puzzle_hashes_allowed():
            async with env.wallet_state_manager.new_action_scope(wallet_environments.tx_config, push=True) as scope:
                coins = await wallet.select_coins(uint64(1), scope)
                [coin] = coins
                await wallet.generate_signed_transaction(
                    [uint64(coin.amount // 2)], [coin.puzzle_hash], scope, coins=coins
                )
        [tx] = scope.side_effects.transactions
        assert tx.spend_bundle is not None
        assert uncommitted != coin.puzzle_hash
        assert {addition.puzzle_hash for addition in tx.spend_bundle.additions()} == {coin.puzzle_hash, uncommitted}
        assert await store.get_used_count(wallet.id()) > used_before


def test_wallet_command_parsing() -> None:
    bare_rpc = NeedsWalletRPC(client_info=None, wallet_rpc_port=None, fingerprint=None)
    tx_args = {**STANDARD_TX_ENDPOINT_ARGS, "rpc_info": bare_rpc}
    puzzle_hash = bytes32([1] * 32)
    address = encode_puzzle_hash(puzzle_hash, "txch")
    cli_address = CliAddress(puzzle_hash=puzzle_hash, original_address=address, address_type=AddressType.XCH)
    identifier = bytes32([2] * 32)

    check_click_parsing(
        GetTransactionCMD(rpc_info=bare_rpc, wallet_id=1, tx_id=identifier.hex(), verbose=1),
        "-tx",
        identifier.hex(),
        "-v",
    )
    check_click_parsing(
        GetTransactionsCMD(
            rpc_info=bare_rpc,
            wallet_id=2,
            offset=3,
            limit=4,
            verbose=1,
            paginate=False,
            sort_key=SortKey.RELEVANCE,
            sort_by_height=True,
            reverse=True,
            clawback=True,
        ),
        "-i",
        "2",
        "-o",
        "3",
        "-l",
        "4",
        "-v",
        "--no-paginate",
        "--sort-by-height",
        "--reverse",
        "--clawback",
    )
    check_click_parsing(
        SendCMD(
            **{
                **tx_args,
                "wallet_id": 2,
                "amount": CliAmount(mojos=False, amount=Decimal("1")),
                "memo": "memo",
                "address": cli_address,
                "override": True,
                "clawback_time": 5,
            }
        ),
        "-i",
        "2",
        "-a",
        "1",
        "-e",
        "memo",
        "-t",
        address,
        "-o",
        "--clawback_time",
        "5",
        context=ChiaCliContext(expected_prefix="txch"),
    )
    check_click_parsing(
        ShowCMD(rpc_info=bare_rpc, wallet_type=WalletType.STANDARD_WALLET.name.lower()), "-w", "standard_wallet"
    )
    check_click_parsing(GetAddressCMD(rpc_info=bare_rpc, wallet_id=2, new_address=True), "-i", "2", "-n")
    check_click_parsing(
        ClawbackCMD(**{**tx_args, "wallet_id": 1, "tx_ids": identifier.hex(), "force": True}),
        "-ids",
        identifier.hex(),
        "--force",
    )
    check_click_parsing(DeleteUnconfirmedTransactionsCMD(rpc_info=bare_rpc, wallet_id=2), "-i", "2")
    check_click_parsing(GetDerivationIndexCMD(rpc_info=bare_rpc))
    check_click_parsing(
        SignMessageCMD(rpc_info=bare_rpc, address=cli_address, hex_message="abcd"),
        "-a",
        address,
        "-m",
        "abcd",
        context=ChiaCliContext(expected_prefix="txch"),
    )
    check_click_parsing(UpdateDerivationIndexCMD(rpc_info=bare_rpc, index=100), "-i", "100")
    check_click_parsing(
        AddTokenCMD(rpc_info=bare_rpc, asset_id=identifier, token_name="token"),
        "-id",
        identifier.hex(),
        "-n",
        "token",
    )
    check_click_parsing(
        MakeOfferCMD(
            rpc_info=bare_rpc,
            offers=("1:1",),
            requests=("2:2",),
            filepath=Path("offer.txt"),
            fee=uint64(0),
            reuse=True,
            override=False,
            valid_at=100,
            expires_at=150,
        ),
        "-o",
        "1:1",
        "-r",
        "2:2",
        "-p",
        "offer.txt",
        "--reuse",
        "--valid-at",
        "100",
        "--expires-at",
        "150",
    )
    check_click_parsing(
        GetOffersCMD(
            rpc_info=bare_rpc,
            offer_id=identifier,
            filepath="offer.txt",
            exclude_my_offers=True,
            exclude_taken_offers=True,
            include_completed=True,
            summaries=True,
            sort_by_relevance=False,
            reverse=True,
        ),
        "-id",
        identifier.hex(),
        "-p",
        "offer.txt",
        "-em",
        "-et",
        "-ic",
        "-s",
        "--sort-by-confirmed-height",
        "-r",
    )
    check_click_parsing(
        TakeOfferCMD(**{**tx_args, "path_or_hex": "offer-data", "examine_only": True}),
        "offer-data",
        "-e",
    )
    check_click_parsing(
        CancelOfferCMD(**{**tx_args, "offer_id": identifier, "insecure": True}),
        "-id",
        identifier.hex(),
        "--insecure",
    )
    check_click_parsing(
        CheckWalletCMD(context=ChiaCliContext(), verbose=True, db_path="wallet.sqlite"),
        "-v",
        "--db-path",
        "wallet.sqlite",
    )


def test_get_wallet_db_path_v2_r1() -> None:
    root_path: Path = Path("/x/y/z/.chia/mainnet").resolve()
    config: dict[str, Any] = {
        "database_path": "wallet/db/blockchain_wallet_v2_r1_CHALLENGE_KEY.sqlite",
        "selected_network": "mainnet",
    }
    fingerprint: str = "1234567890"
    wallet_db_path: Path = get_wallet_db_path(root_path, config, fingerprint)

    assert wallet_db_path == root_path.joinpath("wallet/db/blockchain_wallet_v2_r1_mainnet_1234567890.sqlite")


def test_get_wallet_db_path_v2() -> None:
    root_path: Path = Path("/x/y/z/.chia/mainnet").resolve()
    config: dict[str, Any] = {
        "database_path": "wallet/db/blockchain_wallet_v2_CHALLENGE_KEY.sqlite",
        "selected_network": "mainnet",
    }
    fingerprint: str = "1234567890"
    wallet_db_path: Path = get_wallet_db_path(root_path, config, fingerprint)

    assert wallet_db_path == root_path.joinpath("wallet/db/blockchain_wallet_v2_r1_mainnet_1234567890.sqlite")


def test_get_wallet_db_path_v1() -> None:
    root_path: Path = Path("/x/y/z/.chia/mainnet").resolve()
    config: dict[str, Any] = {
        "database_path": "wallet/db/blockchain_wallet_v1_CHALLENGE_KEY.sqlite",
        "selected_network": "mainnet",
    }
    fingerprint: str = "1234567890"
    wallet_db_path: Path = get_wallet_db_path(root_path, config, fingerprint)

    assert wallet_db_path == root_path.joinpath("wallet/db/blockchain_wallet_v2_r1_mainnet_1234567890.sqlite")


def test_get_wallet_db_path_testnet() -> None:
    root_path: Path = Path("/x/y/z/.chia/testnet").resolve()
    config: dict[str, Any] = {
        "database_path": "wallet/db/blockchain_wallet_v2_CHALLENGE_KEY.sqlite",
        "selected_network": "testnet",
    }
    fingerprint: str = "1234567890"
    wallet_db_path: Path = get_wallet_db_path(root_path, config, fingerprint)

    assert wallet_db_path == root_path.joinpath("wallet/db/blockchain_wallet_v2_r1_testnet_1234567890.sqlite")


@pytest.mark.limit_consensus_modes(allowed=[ConsensusMode.HARD_FORK_2_0])
@pytest.mark.anyio
async def test_wallet_has_no_server(
    simulator_and_wallet: tuple[list[FullNodeSimulator], list[tuple[WalletNode, ChiaServer]], BlockTools],
) -> None:
    _full_nodes, wallets, _bt = simulator_and_wallet
    _wallet_node, wallet_server = wallets[0]

    assert wallet_server.webserver is None
