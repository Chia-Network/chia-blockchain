from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import pytest
from chia_rs import CoinState
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint8, uint32, uint64

from chia._tests.environments.wallet import WalletStateTransition, WalletTestFramework
from chia.protocols.outbound_message import NodeType
from chia.types.blockchain_format.coin import Coin
from chia.wallet.remote_wallet.remote_info import RemoteInfo
from chia.wallet.remote_wallet.remote_wallet import RemoteWallet
from chia.wallet.util.wallet_types import WalletType
from chia.wallet.wallet import Wallet
from chia.wallet.wallet_action_scope import CoinSubscription
from chia.wallet.wallet_coin_record import WalletCoinRecord
from chia.wallet.wallet_info import WalletInfo
from chia.wallet.wallet_request_types import RegisterRemoteCoins


@pytest.mark.parametrize(
    "wallet_environments",
    [
        {"num_environments": 1, "blocks_needed": [2], "reuse_puzhash": True},
    ],
    indirect=True,
)
@pytest.mark.limit_consensus_modes(reason="irrelevant")
@pytest.mark.anyio
async def test_remote_coin_registration_and_persistence(wallet_environments: WalletTestFramework) -> None:
    env = wallet_environments.environments[0]
    wsm = env.wallet_state_manager

    # Fund four external coins in one transaction: an unassigned subscription, a single registration, and a batch.
    outputs = {bytes32([i] * 32): uint64(i) for i in range(1, 5)}
    async with wsm.new_action_scope(wallet_environments.tx_config, push=True) as action_scope:
        await env.xch_wallet.generate_signed_transaction(
            amounts=list(outputs.values()), puzzle_hashes=list(outputs), action_scope=action_scope
        )
    [tx] = action_scope.side_effects.transactions

    await wallet_environments.process_pending_states(
        [
            WalletStateTransition(
                pre_block_balance_updates={1: {"set_remainder": True}},
                post_block_balance_updates={1: {"set_remainder": True}},
            )
        ]
    )

    unassigned, single, batch_a, batch_b = (
        next(coin.name() for coin in tx.additions if coin.puzzle_hash == ph and coin.amount == amount)
        for ph, amount in outputs.items()
    )

    # Interest without a remote wallet must not create a wallet coin record.
    async with wsm.new_action_scope(wallet_environments.tx_config, push=True) as action_scope:
        async with action_scope.use() as interface:
            interface.side_effects.coin_subscriptions.append(CoinSubscription(target=unassigned))

    await wallet_environments.process_pending_states([WalletStateTransition()])
    assert await wsm.coin_store.get_coin_record(unassigned) is None

    async with wsm.lock:
        remote_wallet = await RemoteWallet.create_new_remote_wallet(wsm, env.xch_wallet)
    remote_id = remote_wallet.id()
    await env.change_balances({remote_id: {"init": True}})

    for coin_ids in ([single], [batch_a, batch_b]):
        for coin_id in coin_ids:
            assert await wsm.coin_store.get_coin_record(coin_id) is None
        await env.rpc_client.register_remote_coins(RegisterRemoteCoins(wallet_id=remote_id, coin_ids=coin_ids))
        await wallet_environments.process_pending_states(
            [
                WalletStateTransition(
                    pre_block_balance_updates={remote_id: {"set_remainder": True}},
                    post_block_balance_updates={remote_id: {"set_remainder": True}},
                )
            ]
        )
        for coin_id in coin_ids:
            record = await wsm.coin_store.get_coin_record(coin_id)
            assert record is not None
            assert record.wallet_type == WalletType.REMOTE
            assert record.wallet_id == remote_id
    assert await wsm.coin_store.get_coin_record(unassigned) is None


@pytest.mark.parametrize(
    "wallet_environments",
    [
        {"num_environments": 1, "blocks_needed": [1], "reuse_puzhash": True},
    ],
    indirect=True,
)
@pytest.mark.limit_consensus_modes(reason="irrelevant")
@pytest.mark.anyio
async def test_remote_coin_states_handle_reorg_and_newly_recognized_owner(
    wallet_environments: WalletTestFramework,
) -> None:
    env = wallet_environments.environments[0]
    wallet: Wallet = env.xch_wallet
    wsm = env.wallet_state_manager
    peer = env.node.server.get_connections(NodeType.FULL_NODE)[0]

    async with wsm.lock:
        remote_wallet = await RemoteWallet.create_new_remote_wallet(wsm, wallet, name="Remote Wallet #1")

    # A reorged-out coin state has created_height=None; interest alone must not resurrect its record.
    reorged_coin = Coin(bytes32([41] * 32), bytes32([42] * 32), uint64(1))
    await remote_wallet.register_remote_coins([reorged_coin.name()])
    assert await wsm.add_coin_states([CoinState(reorged_coin, None, None)], peer, None)
    assert await wsm.coin_store.get_coin_record(reorged_coin.name()) is None

    # Pick a puzzle hash that the standard wallet already owns so that
    # get_wallet_identifier_for_puzzle_hash will return STANDARD_WALLET.
    derivation_record = await wsm.get_unused_derivation_record(wallet.id())
    owned_ph = derivation_record.puzzle_hash

    # Fabricate a coin at height 1 with that puzzle hash.
    coin = Coin(bytes32(bytes([51] * 32)), owned_ph, uint64(1))
    coin_id = coin.name()

    # Simulate the state where this coin was first processed when the puzzle
    # hash was NOT yet known, and the interest-only REMOTE path stored it.
    await remote_wallet.register_remote_coins([coin_id])
    remote_record = WalletCoinRecord(
        coin, uint32(1), uint32(0), False, False, WalletType.REMOTE, int(remote_wallet.id())
    )
    await wsm.coin_store.add_coin_record(remote_record)

    record = await wsm.coin_store.get_coin_record(coin_id)
    assert record is not None
    assert record.wallet_type == WalletType.REMOTE

    # Re-processing the same state should now replace the interest-only record with the actual owner.
    assert await wsm.add_coin_states([CoinState(coin, None, uint32(1))], peer, None)

    record = await wsm.coin_store.get_coin_record(coin_id)
    assert record is not None
    assert record.wallet_type == WalletType.STANDARD_WALLET
    assert record.wallet_id == int(wallet.id())


@pytest.mark.parametrize(
    "wallet_environments",
    [
        {"num_environments": 1, "blocks_needed": [1]},
    ],
    indirect=True,
)
@pytest.mark.limit_consensus_modes(reason="irrelevant")
@pytest.mark.anyio
async def test_remote_wallet_creation_and_subscription_recovery(wallet_environments: WalletTestFramework) -> None:
    env = wallet_environments.environments[0]
    wallet: Wallet = env.xch_wallet
    wsm = env.wallet_state_manager

    async with wsm.lock:
        remote_wallet = await RemoteWallet.create_new_remote_wallet(wsm, wallet)

    assert remote_wallet.id() > 0
    assert remote_wallet.get_name() == "Remote Wallet #1"
    assert remote_wallet.type() == WalletType.REMOTE
    assert remote_wallet.require_derivation_paths() is False

    assert await wsm.remote_coin_store.add_coin_ids([], remote_wallet.id()) == 0

    # If a remote wallet already exists, creation is rejected.
    async with wsm.lock:
        with pytest.raises(ValueError, match="Only one RemoteWallet instance is supported"):
            await RemoteWallet.create_new_remote_wallet(wsm, wallet, name="Remote Wallet #2")

    coin_ids = [bytes32.zeros, bytes32([2] * 32)]
    await remote_wallet.register_remote_coins(coin_ids)
    assert set(await wsm.remote_coin_store.get_coin_ids(remote_wallet.id())) == set(coin_ids)

    # Loading a wallet from its saved info must restore missing in-memory subscriptions.
    for coin_id in coin_ids:
        del wsm.subscription_cache[coin_id]
    reloaded_wallet = await RemoteWallet.create(wsm, wallet, remote_wallet.wallet_info)
    assert set(await wsm.remote_coin_store.get_coin_ids(reloaded_wallet.id())) == set(coin_ids)
    for coin_id in coin_ids:
        assert remote_wallet.id() in wsm.subscription_cache[coin_id]

    # Restarting the wallet node must discover the saved wallet and restore both subscriptions.
    env.node._close()
    await env.node._await_closed()
    await env.node._start()

    restarted_wsm = env.node.wallet_state_manager
    loaded_remote_wallet = restarted_wsm.get_existing_remote_wallet()
    assert loaded_remote_wallet is not None
    assert isinstance(loaded_remote_wallet, RemoteWallet)
    assert loaded_remote_wallet.id() == remote_wallet.id()
    for coin_id in coin_ids:
        assert loaded_remote_wallet.id() in restarted_wsm.subscription_cache[coin_id]


@pytest.mark.anyio
async def test_register_remote_coins_with_existing_ids_still_subscribes() -> None:
    coin_id_1 = bytes32(bytes([1] * 32))
    wallet = RemoteWallet()
    wallet.wallet_info = WalletInfo(
        uint32(7), "Remote Wallet #7", uint8(WalletType.REMOTE.value), bytes(RemoteInfo()).hex()
    )
    wallet.remote_info = RemoteInfo()
    wallet.wallet_state_manager = AsyncMock()
    wallet.wallet_state_manager._add_subscriptions = AsyncMock()
    wallet.wallet_state_manager.remote_coin_store = Mock()
    wallet.wallet_state_manager.remote_coin_store.add_coin_ids = AsyncMock(return_value=0)

    await wallet.register_remote_coins([])
    wallet.wallet_state_manager.remote_coin_store.add_coin_ids.assert_not_awaited()
    wallet.wallet_state_manager._add_subscriptions.assert_not_awaited()

    await wallet.register_remote_coins([coin_id_1, coin_id_1])

    wallet.wallet_state_manager.remote_coin_store.add_coin_ids.assert_awaited_once_with(
        [coin_id_1], wallet.wallet_info.id
    )
    wallet.wallet_state_manager._add_subscriptions.assert_awaited_once_with(
        [CoinSubscription(target=coin_id_1, wallet_id=wallet.wallet_info.id)]
    )
