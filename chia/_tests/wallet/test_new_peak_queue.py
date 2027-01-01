from __future__ import annotations

import asyncio
import logging
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import anyio
import pytest
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint32

from chia.protocols.wallet_protocol import CoinStateUpdate
from chia.server.ws_connection import WSChiaConnection
from chia.util.task_referencer import create_referenced_task
from chia.wallet.util.new_peak_queue import NewPeakQueue, NewPeakQueueTypes
from chia.wallet.wallet_node import WalletNode


def _make_queue() -> NewPeakQueue:
    return NewPeakQueue(asyncio.PriorityQueue())


@pytest.mark.anyio
@pytest.mark.parametrize(
    "item_type",
    [
        NewPeakQueueTypes.COIN_ID_SUBSCRIPTION,
        NewPeakQueueTypes.PUZZLE_HASH_SUBSCRIPTION,
        NewPeakQueueTypes.FULL_NODE_STATE_UPDATED,
    ],
)
async def test_pending_until_item_processed(item_type: NewPeakQueueTypes) -> None:
    queue = _make_queue()
    await {
        NewPeakQueueTypes.COIN_ID_SUBSCRIPTION: lambda: queue.subscribe_to_coin_ids([bytes32.random()]),
        NewPeakQueueTypes.PUZZLE_HASH_SUBSCRIPTION: lambda: queue.subscribe_to_puzzle_hashes([bytes32.random()]),
        NewPeakQueueTypes.FULL_NODE_STATE_UPDATED: lambda: queue.full_node_state_updated(
            CoinStateUpdate(uint32(1), uint32(0), bytes32(b"\0" * 32), []),
            cast(WSChiaConnection, MagicMock()),
        ),
    }[item_type]()

    assert queue.has_pending_data_process_items()
    async with queue.next_item() as item:
        assert item.item_type == item_type
        assert queue.has_pending_data_process_items()
    assert not queue.has_pending_data_process_items()


@pytest.mark.anyio
async def test_new_peak_wallet_does_not_affect_pending_counter() -> None:
    queue = _make_queue()
    await queue.new_peak_wallet(cast(Any, MagicMock()), cast(WSChiaConnection, MagicMock()))
    assert not queue.has_pending_data_process_items()
    async with queue.next_item() as item:
        assert item.item_type == NewPeakQueueTypes.NEW_PEAK_WALLET
        assert not queue.has_pending_data_process_items()
    assert not queue.has_pending_data_process_items()


@pytest.mark.anyio
async def test_multiple_pending_items_clear_only_after_all_processed() -> None:
    queue = _make_queue()
    await queue.subscribe_to_coin_ids([bytes32.random()])
    await queue.subscribe_to_puzzle_hashes([bytes32.random()])

    async with queue.next_item():
        assert queue.has_pending_data_process_items()
    assert queue.has_pending_data_process_items()

    async with queue.next_item():
        assert queue.has_pending_data_process_items()
    assert not queue.has_pending_data_process_items()


def _make_bare_wallet_node(queue: NewPeakQueue) -> WalletNode:
    # WalletNode.__new__ skips the full constructor so tests only need the
    # attributes used by _process_new_subscriptions().
    node = WalletNode.__new__(WalletNode)
    node._new_peak_queue = queue
    node._shut_down = False
    node.log = logging.getLogger(__name__)
    return node


@pytest.mark.anyio
async def test_process_new_subscriptions_marks_item_processed_on_exception() -> None:
    queue = _make_queue()
    node = _make_bare_wallet_node(queue)
    peer = MagicMock()
    peer.close = AsyncMock()

    async def failing_state_update(coin_state_update: CoinStateUpdate, peer: WSChiaConnection) -> None:
        node._shut_down = True
        raise RuntimeError("simulated failure")

    setattr(node, "state_update_received", failing_state_update)
    await queue.full_node_state_updated(
        CoinStateUpdate(uint32(1), uint32(0), bytes32(b"\0" * 32), []),
        cast(WSChiaConnection, peer),
    )
    assert queue.has_pending_data_process_items()

    with anyio.fail_after(5):
        await node._process_new_subscriptions()

    assert not queue.has_pending_data_process_items()


@pytest.mark.anyio
async def test_process_new_subscriptions_marks_item_processed_on_cancel() -> None:
    queue = _make_queue()
    node = _make_bare_wallet_node(queue)
    started = asyncio.Event()

    async def blocking_state_update(coin_state_update: CoinStateUpdate, peer: WSChiaConnection) -> None:
        started.set()
        await asyncio.Event().wait()

    setattr(node, "state_update_received", blocking_state_update)
    await queue.full_node_state_updated(
        CoinStateUpdate(uint32(1), uint32(0), bytes32(b"\0" * 32), []),
        cast(WSChiaConnection, MagicMock()),
    )

    task = create_referenced_task(node._process_new_subscriptions())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not queue.has_pending_data_process_items()


@pytest.mark.anyio
async def test_process_new_subscriptions_keeps_captured_queue_after_replacement() -> None:
    queue_a = _make_queue()
    queue_b = _make_queue()
    node = _make_bare_wallet_node(queue_a)
    started = asyncio.Event()
    release = asyncio.Event()

    async def blocking_state_update(coin_state_update: CoinStateUpdate, peer: WSChiaConnection) -> None:
        started.set()
        await release.wait()

    setattr(node, "state_update_received", blocking_state_update)
    await queue_a.full_node_state_updated(
        CoinStateUpdate(uint32(1), uint32(0), bytes32(b"\0" * 32), []),
        cast(WSChiaConnection, MagicMock()),
    )
    await queue_b.subscribe_to_puzzle_hashes([bytes32.random()])

    task = create_referenced_task(node._process_new_subscriptions())
    with anyio.fail_after(5):
        await started.wait()
        node._new_peak_queue = queue_b
        release.set()
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert queue_b.has_pending_data_process_items()
    assert not queue_a.has_pending_data_process_items()
