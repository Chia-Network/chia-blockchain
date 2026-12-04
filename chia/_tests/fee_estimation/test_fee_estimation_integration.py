from __future__ import annotations

import types

import pytest
from chia_rs import ELIGIBLE_FOR_FF, Coin, G2Element, SpendBundle, SpendBundleConditions, SpendConditions
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint32, uint64

from chia._tests.core.mempool.test_mempool_fee_estimator import unconfirmed_txs
from chia._tests.core.mempool.test_mempool_manager import (
    TEST_COIN,
    TEST_TIMESTAMP,
    TestCoins,
    advance_mempool,
    create_test_block_record,
    generate_and_add_spendbundle,
    instantiate_mempool_manager,
    make_singleton_spend,
    make_test_conds,
    mk_coin_spend,
    setup_mempool,
    spend_bundle_from_conditions,
    zero_calls_get_coin_records,
)
from chia.full_node.bitcoin_fee_estimator import BitcoinFeeEstimator, create_bitcoin_fee_estimator
from chia.full_node.fee_estimation import (
    EmptyFeeMempoolInfo,
    EmptyMempoolInfo,
    FeeBlockInfo,
    FeeMempoolInfo,
    MempoolInfo,
    MempoolItemInfo,
)
from chia.full_node.fee_estimator_interface import FeeEstimatorInterface
from chia.full_node.fee_tracker import FeeTracker
from chia.full_node.mempool import Mempool, MempoolRemoveReason
from chia.full_node.mempool_manager import MempoolManager
from chia.simulator.block_tools import test_constants
from chia.simulator.wallet_tools import WalletTool
from chia.types.clvm_cost import CLVMCost
from chia.types.condition_opcodes import ConditionOpcode
from chia.types.fee_rate import FeeRate, FeeRateV2
from chia.types.mempool_inclusion_status import MempoolInclusionStatus
from chia.types.mempool_item import MempoolItem


def make_mempoolitem() -> MempoolItem:
    wallet_tool = WalletTool(test_constants)
    ph = wallet_tool.get_new_puzzlehash()
    coin = Coin(ph, ph, uint64(10000))
    spend_bundle = wallet_tool.generate_signed_transaction(uint64(10000), ph, coin)
    cost = uint64(1000000)
    block_height = 1

    fee = uint64(10000000)
    spends: list[SpendConditions] = []
    conds = SpendBundleConditions(spends, 0, 0, 0, None, None, [], cost, 0, 0, False, 0, 0, 0, 0, 0, 0, 0)
    mempool_item = MempoolItem(
        spend_bundle.aggregated_signature,
        fee,
        conds,
        spend_bundle.name(),
        uint32(block_height),
    )
    return mempool_item


class FeeEstimatorInterfaceIntegrationVerificationObject(FeeEstimatorInterface):
    add_mempool_item_called_count: int = 0
    remove_mempool_item_called_count: int = 0
    new_block_called_count: int = 0
    current_block_height: int = 0

    def new_block_height(self, block_height: uint32, timestamp: uint64) -> None:
        self.current_block_height: int = block_height

    def new_block(self, block_info: FeeBlockInfo) -> None:
        """A new block has been added to the blockchain"""
        self.current_block_height = block_info.block_height
        self.new_block_called_count += 1

    def add_mempool_item(self, mempool_info: FeeMempoolInfo, mempool_item: MempoolItemInfo) -> None:
        """A MempoolItem (transaction and associated info) has been added to the mempool"""
        self.add_mempool_item_called_count += 1

    def remove_mempool_item(self, mempool_info: FeeMempoolInfo, mempool_item: MempoolItemInfo) -> None:
        """A MempoolItem (transaction and associated info) has been removed from the mempool"""
        self.remove_mempool_item_called_count += 1

    def estimate_fee_rate(self, *, time_offset_seconds: int) -> FeeRateV2:
        """time_offset_seconds: number of seconds into the future for which to estimate fee"""
        return FeeRateV2(0)

    def mempool_size(self) -> CLVMCost:
        """Report last seen mempool size"""
        return CLVMCost(uint64(0))

    def mempool_max_size(self) -> CLVMCost:
        """Report current mempool max "size" (i.e. CLVM cost)"""
        return CLVMCost(uint64(0))

    def get_mempool_info(self) -> FeeMempoolInfo:
        """Report Mempool current configuration and state"""
        return EmptyFeeMempoolInfo


def test_mempool_fee_estimator_init() -> None:
    max_block_cost = uint64(1000 * 1000)
    fee_estimator = create_bitcoin_fee_estimator(max_block_cost)
    mempool = Mempool(EmptyMempoolInfo, fee_estimator)
    assert mempool.fee_estimator


test_mempool_info = MempoolInfo(
    max_size_in_cost=CLVMCost(uint64(5000000)),
    minimum_fee_per_cost_to_replace=FeeRate(uint64(5)),
    max_block_clvm_cost=CLVMCost(uint64(1000000)),
)


def test_mempool_fee_estimator_add_item() -> None:
    fee_estimator = FeeEstimatorInterfaceIntegrationVerificationObject()
    mempool = Mempool(test_mempool_info, fee_estimator)
    item = make_mempoolitem()
    mempool.add_to_pool(item)
    assert mempool.fee_estimator.add_mempool_item_called_count == 1  # type: ignore[attr-defined]


def test_item_not_removed_if_not_added() -> None:
    for reason in MempoolRemoveReason:
        fee_estimator = FeeEstimatorInterfaceIntegrationVerificationObject()
        mempool = Mempool(test_mempool_info, fee_estimator)
        item = make_mempoolitem()
        with pytest.raises(KeyError):
            mempool.remove_from_pool([item.name], reason)
        assert mempool.fee_estimator.remove_mempool_item_called_count == 0  # type: ignore[attr-defined]


def test_mempool_fee_estimator_remove_item() -> None:
    should_call_fee_estimator_remove: dict[MempoolRemoveReason, int] = {
        MempoolRemoveReason.BLOCK_INCLUSION: 0,
        MempoolRemoveReason.CONFLICT: 1,
        MempoolRemoveReason.POOL_FULL: 1,
    }
    for reason, call_count in should_call_fee_estimator_remove.items():
        fee_estimator = FeeEstimatorInterfaceIntegrationVerificationObject()
        mempool = Mempool(test_mempool_info, fee_estimator)
        item = make_mempoolitem()
        mempool.add_to_pool(item)
        mempool.remove_from_pool([item.name], reason)
        assert mempool.fee_estimator.remove_mempool_item_called_count == call_count  # type: ignore[attr-defined]


def test_mempool_manager_fee_estimator_new_block() -> None:
    fee_estimator = FeeEstimatorInterfaceIntegrationVerificationObject()
    mempool = Mempool(test_mempool_info, fee_estimator)
    item = make_mempoolitem()
    height = uint32(4)
    included_items = [
        MempoolItemInfo(
            cost=item.cost, fee=item.fee, height_added_to_mempool=item.height_added_to_mempool, name=item.name
        )
    ]
    mempool.fee_estimator.new_block(FeeBlockInfo(height, included_items))
    assert mempool.fee_estimator.new_block_called_count == 1  # type: ignore[attr-defined]


def test_current_block_height_init() -> None:
    fee_estimator = FeeEstimatorInterfaceIntegrationVerificationObject()
    mempool = Mempool(test_mempool_info, fee_estimator)
    assert mempool.fee_estimator.current_block_height == uint32(0)  # type: ignore[attr-defined]


def test_current_block_height_add() -> None:
    fee_estimator = FeeEstimatorInterfaceIntegrationVerificationObject()
    mempool = Mempool(test_mempool_info, fee_estimator)
    item = make_mempoolitem()
    height = uint32(7)
    fee_estimator.new_block_height(block_height=height, timestamp=TEST_TIMESTAMP)
    mempool.add_to_pool(item)
    assert mempool.fee_estimator.current_block_height == height  # type: ignore[attr-defined]


def test_current_block_height_remove() -> None:
    fee_estimator = FeeEstimatorInterfaceIntegrationVerificationObject()
    mempool = Mempool(test_mempool_info, fee_estimator)
    item = make_mempoolitem()
    height = uint32(8)
    fee_estimator.new_block_height(block_height=height, timestamp=TEST_TIMESTAMP)
    mempool.add_to_pool(item)
    mempool.remove_from_pool([item.name], MempoolRemoveReason.CONFLICT)
    assert mempool.fee_estimator.current_block_height == height  # type: ignore[attr-defined]


def test_current_block_height_new_block_height() -> None:
    fee_estimator = FeeEstimatorInterfaceIntegrationVerificationObject()
    mempool = Mempool(test_mempool_info, fee_estimator)
    height = uint32(9)
    mempool.fee_estimator.new_block_height(block_height=height, timestamp=TEST_TIMESTAMP)
    assert mempool.fee_estimator.current_block_height == height  # type: ignore[attr-defined]


def test_current_block_height_new_block() -> None:
    fee_estimator = FeeEstimatorInterfaceIntegrationVerificationObject()
    mempool = Mempool(test_mempool_info, fee_estimator)
    height = uint32(10)
    included_items: list[MempoolItemInfo] = []
    mempool.fee_estimator.new_block(FeeBlockInfo(height, included_items))
    assert mempool.fee_estimator.current_block_height == height  # type: ignore[attr-defined]


def test_current_block_height_new_height_then_new_block() -> None:
    fee_estimator = FeeEstimatorInterfaceIntegrationVerificationObject()
    mempool = Mempool(test_mempool_info, fee_estimator)
    height = uint32(11)
    included_items: list[MempoolItemInfo] = []
    fee_estimator.new_block_height(block_height=uint32(height - 1), timestamp=TEST_TIMESTAMP)
    mempool.fee_estimator.new_block(FeeBlockInfo(height, included_items))
    assert mempool.fee_estimator.current_block_height == height  # type: ignore[attr-defined]


def test_current_block_height_new_block_then_new_height() -> None:
    fee_estimator = FeeEstimatorInterfaceIntegrationVerificationObject()
    mempool = Mempool(test_mempool_info, fee_estimator)
    height = uint32(12)
    included_items: list[MempoolItemInfo] = []
    fee_estimator.new_block_height(block_height=uint32(height - 1), timestamp=TEST_TIMESTAMP)
    mempool.fee_estimator.new_block(FeeBlockInfo(height, included_items))
    fee_estimator.new_block_height(block_height=uint32(height + 1), timestamp=TEST_TIMESTAMP)
    assert mempool.fee_estimator.current_block_height == height + 1  # type: ignore[attr-defined]


@pytest.mark.anyio
async def test_mm_new_peak_changes_fee_estimator_block_height() -> None:
    async with instantiate_mempool_manager(
        zero_calls_get_coin_records, minimum_block_fee_per_cost=uint64(0)
    ) as mempool_manager:
        block2 = create_test_block_record(height=uint32(2))
        await mempool_manager.new_peak(block2, None)
        assert mempool_manager.mempool.fee_estimator.block_height == uint32(2)  # type: ignore[attr-defined]


@pytest.mark.anyio
async def test_mm_calls_new_block_height() -> None:
    async with instantiate_mempool_manager(
        zero_calls_get_coin_records, minimum_block_fee_per_cost=uint64(0)
    ) as mempool_manager:
        new_block_height_called = False

        def test_new_block_height_called(self: FeeEstimatorInterface, block_height: uint32, timestamp: uint64) -> None:
            nonlocal new_block_height_called
            new_block_height_called = True

        # Replace new_block_height with test function
        mempool_manager.fee_estimator.new_block_height = types.MethodType(  # type: ignore[method-assign]
            test_new_block_height_called, mempool_manager.fee_estimator
        )
        block2 = create_test_block_record(height=uint32(2))
        await mempool_manager.new_peak(block2, None)
        assert new_block_height_called


def test_add_tx_called() -> None:
    max_block_cost = uint64(1000 * 1000)
    fee_estimator = create_bitcoin_fee_estimator(max_block_cost)
    mempool = Mempool(test_mempool_info, fee_estimator)
    item = make_mempoolitem()

    add_tx_called = False

    def add_tx_called_fun(self: FeeTracker, mitem: MempoolItem) -> None:
        nonlocal add_tx_called
        add_tx_called = True

    # Replace with test method
    mempool.fee_estimator.tracker.add_tx = types.MethodType(  # type: ignore[attr-defined]
        add_tx_called_fun,
        mempool.fee_estimator.tracker,  # type: ignore[attr-defined]
    )

    mempool.add_to_pool(item)

    assert add_tx_called


def get_fee_tracker(mempool_manager: MempoolManager) -> FeeTracker:
    fee_estimator = mempool_manager.mempool.fee_estimator
    assert isinstance(fee_estimator, BitcoinFeeEstimator)
    return fee_estimator.get_tracker()


@pytest.mark.anyio
async def test_ff_item_evicted_without_its_singleton_counts_as_failed() -> None:
    """
    Covers the scenario where a block melts the singleton of a mempool item's
    fast forward spend to make sure the fee estimator hears about that eviction
    and counts it as failed.
    """
    singleton_spend = make_singleton_spend(bytes32([1] * 32))
    singleton_ph = singleton_spend.coin.puzzle_hash
    coins = TestCoins(coins=[singleton_spend.coin, TEST_COIN], lineage={singleton_ph: singleton_spend})
    async with setup_mempool(coins) as mempool_manager:
        assert mempool_manager.peak is not None
        sb = SpendBundle([singleton_spend, mk_coin_spend(TEST_COIN)], G2Element())
        sb_name = sb.name()
        sb_add_info = await mempool_manager.add_spend_bundle(
            sb,
            make_test_conds(spend_ids=[(singleton_spend.coin, ELIGIBLE_FOR_FF), (TEST_COIN, 0)], cost=1000000),
            sb_name,
            first_added_height=mempool_manager.peak.height,
        )
        assert sb_add_info.status == MempoolInclusionStatus.SUCCESS
        short_horizon = get_fee_tracker(mempool_manager).short_horizon
        assert short_horizon.scale == 1
        # The next block melts the singleton and the item waited through it
        # which is an entire period of the short horizon.
        singleton_coin_id = singleton_spend.coin.name()
        coins.update_lineage(puzzle_hash=singleton_ph, coin_spend=None)
        coins.spend_coin(coin_id=singleton_coin_id)
        await advance_mempool(mempool=mempool_manager, spent_coins=[singleton_coin_id])
        assert mempool_manager.get_mempool_item(sb_name, include_pending=False) is None
        # It counts as failed after waiting a period and not as confirmed
        # within any number of periods.
        assert sum(short_horizon.failed_average[0]) > 0
        assert sum(short_horizon.confirmed_average[-1]) == 0
        # It no longer counts as waiting, in any horizon
        assert unconfirmed_txs(get_fee_tracker(mempool_manager)) == [0, 0, 0]


@pytest.mark.anyio
async def test_item_dropped_by_reorg_no_longer_counts_as_waiting() -> None:
    """
    Covers the scenario where a reorg rebuilds the mempool and an item doesn't
    make it back in, to make sure the fee estimator stops counting it as
    waiting.
    """
    coins = TestCoins(coins=[TEST_COIN], lineage={})
    async with setup_mempool(coins) as mempool_manager:
        assert mempool_manager.peak is not None
        peak_height = mempool_manager.peak.height
        # This item asserts the current peak height, so it's valid now but not
        # after a reorg to a lower peak. It enters the mempool at that peak.
        sb = spend_bundle_from_conditions(conditions=[[ConditionOpcode.ASSERT_HEIGHT_ABSOLUTE, peak_height]])
        sb_name = sb.name()
        sb_conds = await mempool_manager.pre_validate_spendbundle(sb, sb_name)
        sb_add_info = await mempool_manager.add_spend_bundle(sb, sb_conds, sb_name, first_added_height=peak_height)
        assert sb_add_info.status == MempoolInclusionStatus.SUCCESS
        # The fee estimator counts it as waiting, once in each horizon
        fee_tracker = get_fee_tracker(mempool_manager)
        assert unconfirmed_txs(fee_tracker) == [1, 1, 1]
        reorg_peak_height = peak_height - 1
        await mempool_manager.new_peak(
            new_peak=create_test_block_record(height=uint32(reorg_peak_height)), spent_coins=None
        )
        # The item doesn't make it back into the mempool, so the fee estimator
        # stops counting it as waiting.
        assert mempool_manager.get_mempool_item(sb_name, include_pending=False) is None
        assert unconfirmed_txs(fee_tracker) == [0, 0, 0]


@pytest.mark.anyio
@pytest.mark.parametrize("optimized_path", [False, True])
async def test_item_from_pending_cache_counts_from_new_peak(optimized_path: bool) -> None:
    """
    Covers the scenario where an item waits in the pending cache and enters the
    mempool on a new peak to make sure the fee estimator counts it as waiting
    from that peak's block.
    """
    coins = TestCoins(coins=[TEST_COIN], lineage={})
    async with setup_mempool(coins) as mempool_manager:
        assert mempool_manager.peak is not None
        # This item asserts the next peak height so it waits in the pending
        # cache until then.
        condition_height = mempool_manager.peak.height + 1
        _, sb_name, result = await generate_and_add_spendbundle(
            mempool_manager=mempool_manager, conditions=[[ConditionOpcode.ASSERT_HEIGHT_ABSOLUTE, condition_height]]
        )
        assert result[1] == MempoolInclusionStatus.PENDING
        # Both cases drain the pending cache
        if optimized_path:
            spent_coins: list[bytes32] | None = []
        else:
            spent_coins = None
        await mempool_manager.new_peak(
            new_peak=create_test_block_record(height=uint32(condition_height)), spent_coins=spent_coins
        )
        assert mempool_manager.get_mempool_item(sb_name, include_pending=False) is not None
        # Waiting items are counted by the block they entered at
        short_horizon = get_fee_tracker(mempool_manager).short_horizon
        entry_block_index = condition_height % len(short_horizon.unconfirmed_txs)
        assert sum(short_horizon.unconfirmed_txs[entry_block_index]) == 1
