from __future__ import annotations

import dataclasses
import random
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any, cast

import pytest
from chia_rs import (
    BlockRecord,
    ConsensusConstants,
    FullBlock,
    HeaderBlock,
    SubEpochChallengeSegment,
    SubEpochSummary,
    SubSlotData,
)
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint8, uint32, uint64

import chia.full_node.weight_proof as weight_proof_module
from chia._tests.conftest import ConsensusMode
from chia._tests.util.blockchain_mock import BlockchainMock
from chia.consensus.block_cache import BlockCache
from chia.consensus.blockchain_interface import BlockRecordsProtocol
from chia.consensus.default_constants import DEFAULT_CONSTANTS
from chia.consensus.full_block_to_block_record import block_to_block_record
from chia.consensus.generator_tools import get_block_header
from chia.consensus.get_block_challenge import pre_sp_tx_block_height
from chia.consensus.pot_iterations import is_overflow_block, validate_pospace_and_get_required_iters
from chia.consensus.stub_mmr_manager import StubMMRManager
from chia.full_node import weight_proof
from chia.full_node.weight_proof import (
    WeightProofHandler,
    _map_sub_epoch_summaries,
    _max_sub_epoch_segments,
    _validate_summaries_weight,
)
from chia.full_node.weight_proof import (
    __validate_pospace as _validate_pospace_impl,
)
from chia.simulator.block_tools import BlockTools
from chia.types.blockchain_format.proof_of_space import is_v2_plot
from chia.util.priority_thread_pool_executor import PriorityThreadPoolExecutor


@pytest.fixture(name="priority_thread_pool")
def priority_thread_pool_fixture() -> Iterator[PriorityThreadPoolExecutor]:
    with PriorityThreadPoolExecutor(max_workers=4) as priority_thread_pool:
        yield priority_thread_pool


def test_max_sub_epoch_segments_mainnet() -> None:
    constants = cast(
        ConsensusConstants,
        SimpleNamespace(SUB_EPOCH_BLOCKS=384, MIN_BLOCKS_PER_CHALLENGE_BLOCK=16),
    )
    assert _max_sub_epoch_segments(constants) == 25


def test_validate_sub_epoch_segments_rejects_excess_segments(monkeypatch: pytest.MonkeyPatch) -> None:
    genesis = bytes32(b"\x00" * 32)
    max_segs = 3
    excess_segments = [SimpleNamespace(sub_epoch_n=0) for _ in range(max_segs + 1)]

    monkeypatch.setattr(
        weight_proof_module,
        "map_segments_by_sub_epoch",
        lambda _segments: {0: excess_segments},
    )
    monkeypatch.setattr(weight_proof_module, "_get_curr_diff_ssi", lambda *_args: (1, 1))
    monkeypatch.setattr(weight_proof_module, "_max_sub_epoch_segments", lambda _constants: max_segs)

    result = weight_proof_module._validate_sub_epoch_segments(
        constants=cast(
            ConsensusConstants,
            SimpleNamespace(
                GENESIS_CHALLENGE=genesis,
                SUB_SLOT_ITERS_STARTING=1,
                SUB_EPOCH_BLOCKS=384,
                MAX_SUB_SLOT_BLOCKS=128,
                MIN_BLOCKS_PER_CHALLENGE_BLOCK=16,
            ),
        ),
        rng=cast(random.Random, SimpleNamespace(choice=lambda seq: 0)),
        sub_epoch_segments=cast(list[SubEpochChallengeSegment], excess_segments),
        summaries=cast(list[SubEpochSummary], [SimpleNamespace(reward_chain_hash=genesis)]),
        height=uint32(0),
    )

    assert result is None


class FakeWeightProof:
    def __init__(self) -> None:
        self.sub_epochs: list[object] = [object()]
        self.recent_chain_data: list[Any] = []


async def load_blocks_dont_validate(
    blocks: list[FullBlock], constants: ConsensusConstants
) -> tuple[
    dict[bytes32, HeaderBlock], dict[uint32, bytes32], dict[bytes32, BlockRecord], dict[uint32, SubEpochSummary]
]:
    header_cache: dict[bytes32, HeaderBlock] = {}
    height_to_hash: dict[uint32, bytes32] = {}
    sub_blocks: dict[bytes32, BlockRecord] = {}
    sub_epoch_summaries: dict[uint32, SubEpochSummary] = {}
    prev_block = None
    difficulty = constants.DIFFICULTY_STARTING
    sub_slot_iters = constants.SUB_SLOT_ITERS_STARTING
    block: FullBlock
    for block in blocks:
        if block.height > 0 and len(block.finished_sub_slots) > 0:
            assert prev_block is not None
            if block.finished_sub_slots[0].challenge_chain.new_difficulty is not None:
                difficulty = block.finished_sub_slots[0].challenge_chain.new_difficulty
            if block.finished_sub_slots[0].challenge_chain.new_sub_slot_iters is not None:
                sub_slot_iters = block.finished_sub_slots[0].challenge_chain.new_sub_slot_iters

        if block.reward_chain_block.challenge_chain_sp_vdf is None:
            assert block.reward_chain_block.signage_point_index == 0
            cc_sp: bytes32 = block.reward_chain_block.pos_ss_cc_challenge_hash
        else:
            cc_sp = block.reward_chain_block.challenge_chain_sp_vdf.output.get_hash()

        required_iters = validate_pospace_and_get_required_iters(
            constants,
            block.reward_chain_block.proof_of_space,
            block.reward_chain_block.pos_ss_cc_challenge_hash,
            cc_sp,
            block.height,
            difficulty,
            uint32(0),  # prev_tx_block(blocks, prev_b), todo need to get height of prev tx block somehow here
            height_agnostic=block.reward_chain_block.proof_of_space.param().strength_v2 is not None,
        )
        assert required_iters is not None

        sub_block = block_to_block_record(
            constants,
            BlockchainMock(sub_blocks, height_to_hash=height_to_hash),
            required_iters,
            block,
            sub_slot_iters,
        )
        sub_blocks[block.header_hash] = sub_block
        height_to_hash[block.height] = block.header_hash
        header_cache[block.header_hash] = get_block_header(block)
        if sub_block.sub_epoch_summary_included is not None:
            sub_epoch_summaries[block.height] = sub_block.sub_epoch_summary_included
        prev_block = block
    return header_cache, height_to_hash, sub_blocks, sub_epoch_summaries


async def _test_map_summaries(
    blocks: list[FullBlock],
    header_cache: dict[bytes32, HeaderBlock],
    height_to_hash: dict[uint32, bytes32],
    sub_blocks: dict[bytes32, BlockRecord],
    summaries: dict[uint32, SubEpochSummary],
    constants: ConsensusConstants,
) -> None:
    curr = sub_blocks[blocks[-1].header_hash]
    orig_summaries: dict[int, SubEpochSummary] = {}
    while curr.height > 0:
        if curr.sub_epoch_summary_included is not None:
            orig_summaries[curr.height] = curr.sub_epoch_summary_included
        # next sub block
        curr = sub_blocks[curr.prev_hash]

    wpf = WeightProofHandler(constants, BlockchainMock(sub_blocks, header_cache, height_to_hash, summaries))

    wp = await wpf.get_proof_of_weight(blocks[-1].header_hash)
    assert wp is not None
    # sub epoch summaries validate hashes
    summaries_here, _, _ = _map_sub_epoch_summaries(
        constants.SUB_EPOCH_BLOCKS,
        constants.GENESIS_CHALLENGE,
        wp.sub_epochs,
        constants.DIFFICULTY_STARTING,
    )
    assert len(summaries_here) == len(orig_summaries)


def _height_dependent_compensation_constants(
    constants: ConsensusConstants, reduction_height: int
) -> ConsensusConstants:
    """
    Make the V2 strength compensation of the strength-2 fixture plots depend on height.
    A lower MIN_PLOT_STRENGTH gives these plots one extra filter bit. The effective filter cap at the
    starting base cancels that bit until the base drops at reduction_height. The compensation is 1
    before reduction_height and 2 at or after it.
    """
    assert constants.HARD_FORK2_HEIGHT == 0
    return constants.replace(
        MIN_PLOT_STRENGTH=uint8(1),
        MAX_EFFECTIVE_PLOT_FILTER_BITS=constants.NUMBER_ZERO_BITS_PLOT_FILTER_V2,
        PLOT_FILTER_V2_RELATIVE_HEIGHT=[uint32(1_000_000_000)] * 8 + [uint32(reduction_height)],
    )


def _block_required_iters(
    constants: ConsensusConstants,
    blocks: BlockRecordsProtocol,
    block: FullBlock,
    difficulty: uint64,
    pre_sp_tx_height: uint32,
) -> uint64:
    rcb = block.reward_chain_block
    if rcb.challenge_chain_sp_vdf is None:
        cc_sp_hash = rcb.pos_ss_cc_challenge_hash
    else:
        cc_sp_hash = rcb.challenge_chain_sp_vdf.output.get_hash()
    required_iters = validate_pospace_and_get_required_iters(
        constants,
        rcb.proof_of_space,
        rcb.pos_ss_cc_challenge_hash,
        cc_sp_hash,
        block.height,
        difficulty,
        pre_sp_tx_height,
        height_agnostic=True,
    )
    assert required_iters is not None
    return required_iters


def _pre_sp_tx_height(constants: ConsensusConstants, blocks: BlockRecordsProtocol, block: FullBlock) -> uint32:
    return pre_sp_tx_block_height(
        constants=constants,
        blocks=blocks,
        prev_b_hash=block.prev_header_hash,
        sp_index=block.reward_chain_block.signage_point_index,
        finished_sub_slots=len(block.finished_sub_slots),
    )


class TestWeightProof:
    @pytest.mark.anyio
    @pytest.mark.limit_consensus_modes(
        allowed=[ConsensusMode.HARD_FORK_3_0, ConsensusMode.HARD_FORK_3_0_AFTER_PHASE_OUT],
        reason="needs a fixture containing V2 proofs",
    )
    async def test_recent_chain_v2_required_iters_use_pre_sp_tx_height(
        self,
        default_400_blocks: list[FullBlock],
        blockchain_constants: ConsensusConstants,
    ) -> None:
        _, _, sub_blocks, _ = await load_blocks_dont_validate(default_400_blocks, blockchain_constants)
        block_cache = BlockCache(sub_blocks, mmr_manager=StubMMRManager())
        distinguishes_heights = False
        for block in default_400_blocks:
            rcb = block.reward_chain_block
            if block.height == 0 or not is_v2_plot(rcb.proof_of_space):
                continue

            pre_sp_tx_height = _pre_sp_tx_height(blockchain_constants, block_cache, block)
            assert pre_sp_tx_height < block.height
            # Place the reduction at the block height so the two heights select different filter eras.
            constants = _height_dependent_compensation_constants(blockchain_constants, block.height)
            difficulty = uint64(sub_blocks[block.header_hash].weight - sub_blocks[block.prev_header_hash].weight)
            expected = _block_required_iters(constants, block_cache, block, difficulty, pre_sp_tx_height)
            if expected != _block_required_iters(constants, block_cache, block, difficulty, block.height):
                distinguishes_heights = True

            # Supply the proof's challenge for both cases to isolate the height selection.
            challenge = rcb.pos_ss_cc_challenge_hash
            required_iters = weight_proof._validate_pospace_recent_chain(
                constants,
                block_cache,
                get_block_header(block),
                challenge,
                difficulty,
                is_overflow_block(constants, rcb.signage_point_index),
                challenge,
            )
            assert required_iters == expected, f"required iterations differ at block height {block.height}"

        assert distinguishes_heights, "no V2 block in the fixture distinguishes the two filter eras"

    @pytest.mark.anyio
    @pytest.mark.limit_consensus_modes(
        allowed=[ConsensusMode.HARD_FORK_3_0, ConsensusMode.HARD_FORK_3_0_AFTER_PHASE_OUT],
        reason="needs a fixture containing V2 proofs",
    )
    async def test_sub_epoch_sample_v2_required_iters_follow_filter_reduction(
        self,
        default_1000_blocks: list[FullBlock],
        blockchain_constants: ConsensusConstants,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        blocks = default_1000_blocks
        header_cache, height_to_hash, sub_blocks, summaries = await load_blocks_dont_validate(
            blocks, blockchain_constants
        )
        blockchain = BlockchainMock(sub_blocks, header_cache, height_to_hash, summaries)
        wp = await WeightProofHandler(blockchain_constants, blockchain).get_proof_of_weight(blocks[-1].header_hash)
        assert wp is not None
        wp_summaries, _ = weight_proof_module._validate_sub_epoch_summaries(blockchain_constants, wp)
        assert wp_summaries is not None
        # The filter reduction starts at the first block of sub-epoch 2.
        reduction_height = 2 * blockchain_constants.SUB_EPOCH_BLOCKS + wp_summaries[2].num_blocks_overflow
        constants = _height_dependent_compensation_constants(blockchain_constants, reduction_height)

        sampled: list[tuple[SubSlotData, uint64]] = []
        validate_pospace = getattr(weight_proof_module, "__validate_pospace")

        def record_validate_pospace(*args: Any, **kwargs: Any) -> uint64 | None:
            required_iters: uint64 | None = validate_pospace(*args, **kwargs)
            assert required_iters is not None
            segment, idx = args[1], args[2]
            sampled.append((segment.sub_slots[idx], required_iters))
            return required_iters

        monkeypatch.setattr(weight_proof_module, "__validate_pospace", record_validate_pospace)

        # Sample every segment of every sub-epoch, not only the segment the seeded RNG picks.
        # Some forced samples fail a later slot-end VDF check that does not depend on proof of
        # space; that failure also occurs without the filter changes. The recorded proof-of-space
        # results come before it, so this loop does not require every sample to validate.
        segments_by_sub_epoch = weight_proof_module.map_segments_by_sub_epoch(wp.sub_epoch_segments)
        peak_height = wp.recent_chain_data[-1].reward_chain_block.height
        for choice in range(max(len(segments) for segments in segments_by_sub_epoch.values())):
            rng = cast(random.Random, SimpleNamespace(choice=lambda seq, c=choice: seq[min(c, len(seq) - 1)]))
            weight_proof_module._validate_sub_epoch_segments(
                constants, rng, wp.sub_epoch_segments, wp_summaries, peak_height
            )
        # The seeded RNG sample, as used by real validation, must pass.
        assert (
            weight_proof_module._validate_sub_epoch_segments(
                constants,
                random.Random(wp_summaries[-2].get_hash()),
                wp.sub_epoch_segments,
                wp_summaries,
                peak_height,
            )
            is not None
        )

        # Total iterations identify a block. The same proof of space can appear in more than one block.
        blocks_by_total_iters = {block.total_iters: block for block in blocks}
        checked_post_reduction = 0
        for sub_slot, required_iters in sampled:
            assert sub_slot.proof_of_space is not None
            if sub_slot.proof_of_space.version != 1:
                continue
            assert sub_slot.total_iters is not None
            block = blocks_by_total_iters[sub_slot.total_iters]
            assert block.reward_chain_block.proof_of_space == sub_slot.proof_of_space
            pre_sp_tx_height = _pre_sp_tx_height(constants, blockchain, block)
            difficulty = uint64(sub_blocks[block.header_hash].weight - sub_blocks[block.prev_header_hash].weight)
            expected = _block_required_iters(constants, blockchain, block, difficulty, pre_sp_tx_height)
            # Samples carry no transaction context. They may use a later filter era, which can only
            # lower the required iterations, but never an earlier one.
            assert required_iters <= expected
            if pre_sp_tx_height >= reduction_height:
                assert required_iters == expected
                if expected != _block_required_iters(constants, blockchain, block, difficulty, uint32(0)):
                    checked_post_reduction += 1

        assert checked_post_reduction > 0

    @pytest.mark.anyio
    @pytest.mark.limit_consensus_modes(
        allowed=[ConsensusMode.HARD_FORK_3_0, ConsensusMode.HARD_FORK_3_0_AFTER_PHASE_OUT],
        reason="needs a fixture containing V2 proofs",
    )
    async def test_recent_chain_pospace_validation_skips_v2_filter(
        self,
        default_400_blocks: list[FullBlock],
        blockchain_constants: ConsensusConstants,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        target_full_block = next(
            block for block in default_400_blocks if block.reward_chain_block.proof_of_space.version == 1
        )
        target_block = get_block_header(target_full_block)

        captured_kwargs: dict[str, object] = {}

        def capture_validate_pospace(*args: object, **kwargs: object) -> uint64:
            captured_kwargs.update(kwargs)
            return uint64(1)

        monkeypatch.setattr(weight_proof, "validate_pospace_and_get_required_iters", capture_validate_pospace)
        monkeypatch.setattr(weight_proof, "pre_sp_tx_block_height", lambda **_: uint32(0))

        required_iters = weight_proof._validate_pospace_recent_chain(
            blockchain_constants,
            BlockCache({}, mmr_manager=StubMMRManager()),
            target_block,
            target_block.reward_chain_block.pos_ss_cc_challenge_hash,
            blockchain_constants.DIFFICULTY_STARTING,
            False,
            target_block.reward_chain_block.pos_ss_cc_challenge_hash,
        )

        assert required_iters == uint64(1)
        assert captured_kwargs["height_agnostic"] is True
        assert "filter_challenge" not in captured_kwargs
        assert "signage_point_index" not in captured_kwargs

    # This test requires at least two sub epoch summaries in the block chain,
    # for some test chains, 400 blocks is not enough
    @pytest.mark.anyio
    async def test_weight_proof_map_summaries_1(
        self, default_1000_blocks: list[FullBlock], blockchain_constants: ConsensusConstants
    ) -> None:
        header_cache, height_to_hash, sub_blocks, summaries = await load_blocks_dont_validate(
            default_1000_blocks, blockchain_constants
        )
        await _test_map_summaries(
            default_1000_blocks, header_cache, height_to_hash, sub_blocks, summaries, blockchain_constants
        )

    @pytest.mark.anyio
    async def test_weight_proof_map_summaries_2(
        self, default_1000_blocks: list[FullBlock], blockchain_constants: ConsensusConstants
    ) -> None:
        header_cache, height_to_hash, sub_blocks, summaries = await load_blocks_dont_validate(
            default_1000_blocks, blockchain_constants
        )
        await _test_map_summaries(
            default_1000_blocks, header_cache, height_to_hash, sub_blocks, summaries, blockchain_constants
        )

    @pytest.mark.anyio
    async def test_weight_proof_summaries_1000_blocks(
        self, default_1000_blocks: list[FullBlock], blockchain_constants: ConsensusConstants
    ) -> None:
        blocks = default_1000_blocks
        header_cache, height_to_hash, sub_blocks, summaries = await load_blocks_dont_validate(
            blocks, blockchain_constants
        )
        wpf = WeightProofHandler(
            blockchain_constants, BlockchainMock(sub_blocks, header_cache, height_to_hash, summaries)
        )
        wp = await wpf.get_proof_of_weight(blocks[-1].header_hash)
        assert wp is not None
        summaries_here, sub_epoch_data_weight, _ = _map_sub_epoch_summaries(
            wpf.constants.SUB_EPOCH_BLOCKS,
            wpf.constants.GENESIS_CHALLENGE,
            wp.sub_epochs,
            wpf.constants.DIFFICULTY_STARTING,
        )
        assert _validate_summaries_weight(blockchain_constants, sub_epoch_data_weight, summaries_here, wp)
        # assert res is not None

    @pytest.mark.anyio
    async def test_weight_proof_bad_peak_hash(
        self, default_1000_blocks: list[FullBlock], blockchain_constants: ConsensusConstants
    ) -> None:
        blocks = default_1000_blocks
        header_cache, height_to_hash, sub_blocks, summaries = await load_blocks_dont_validate(
            blocks, blockchain_constants
        )
        wpf = WeightProofHandler(
            blockchain_constants, BlockchainMock(sub_blocks, header_cache, height_to_hash, summaries)
        )
        wp = await wpf.get_proof_of_weight(bytes32(b"a" * 32))
        assert wp is None

    @pytest.mark.anyio
    async def test_weight_proof_rejects_fewer_than_two_summaries_single_proc(
        self, blockchain_constants: ConsensusConstants, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            weight_proof_module, "_validate_sub_epoch_summaries", lambda _constants, _weight_proof: ([object()], [])
        )
        wpf = WeightProofHandler(blockchain_constants, BlockchainMock({}, {}, {}, {}))
        valid, fork_point = wpf.validate_weight_proof_single_proc(cast(Any, FakeWeightProof()))
        assert not valid
        assert fork_point == 0

    @pytest.mark.anyio
    async def test_weight_proof_rejects_fewer_than_two_summaries_multiprocess_inner(
        self, blockchain_constants: ConsensusConstants
    ) -> None:
        valid, records = await weight_proof_module.validate_weight_proof_inner(
            constants=blockchain_constants,
            executor=None,  # type: ignore[arg-type]
            shutdown_file_name="",
            num_processes=1,
            weight_proof=cast(Any, FakeWeightProof()),
            summaries=cast(list[SubEpochSummary], [object()]),
            sub_epoch_weight_list=[],
            skip_segment_validation=False,
            validate_from=0,
        )
        assert not valid
        assert records == []

    @pytest.mark.anyio
    @pytest.mark.skip(reason="broken")
    async def test_weight_proof_from_genesis(
        self, default_400_blocks: list[FullBlock], blockchain_constants: ConsensusConstants
    ) -> None:
        blocks = default_400_blocks
        header_cache, height_to_hash, sub_blocks, summaries = await load_blocks_dont_validate(
            blocks, blockchain_constants
        )
        wpf = WeightProofHandler(
            blockchain_constants, BlockchainMock(sub_blocks, header_cache, height_to_hash, summaries)
        )
        wp = await wpf.get_proof_of_weight(blocks[-1].header_hash)
        assert wp is not None
        wp = await wpf.get_proof_of_weight(blocks[-1].header_hash)
        assert wp is not None

    @pytest.mark.anyio
    async def test_weight_proof_edge_cases(self, bt: BlockTools, default_400_blocks: list[FullBlock]) -> None:
        # Exercise overflow blocks after empty slots, with both ordinary and
        # normalized VDF proofs. Start just after a summary has been included:
        # the fixture's tip can be awaiting a summary, which BlockTools cannot
        # include while force_overflow=True, causing block generation to loop.
        summary_index = max(
            i
            for i, block in enumerate(default_400_blocks)
            if any(slot.challenge_chain.subepoch_summary_hash is not None for slot in block.finished_sub_slots)
        )
        blocks = default_400_blocks[: summary_index + 1]
        overflow_start = len(blocks)

        blocks = bt.get_consecutive_blocks(
            1, block_list_input=blocks, seed=b"asdfghjkl", force_overflow=True, skip_slots=2
        )

        blocks = bt.get_consecutive_blocks(
            1, block_list_input=blocks, seed=b"asdfghjkl", force_overflow=True, skip_slots=1
        )

        blocks = bt.get_consecutive_blocks(1, block_list_input=blocks, seed=b"asdfghjkl", force_overflow=True)

        blocks = bt.get_consecutive_blocks(
            1, block_list_input=blocks, seed=b"asdfghjkl", force_overflow=True, skip_slots=2
        )

        blocks = bt.get_consecutive_blocks(1, block_list_input=blocks, seed=b"asdfghjkl", force_overflow=True)

        blocks = bt.get_consecutive_blocks(1, block_list_input=blocks, seed=b"asdfghjkl", force_overflow=True)

        blocks = bt.get_consecutive_blocks(1, block_list_input=blocks, seed=b"asdfghjkl", force_overflow=True)

        blocks = bt.get_consecutive_blocks(1, block_list_input=blocks, seed=b"asdfghjkl", force_overflow=True)

        blocks = bt.get_consecutive_blocks(
            1,
            block_list_input=blocks,
            seed=b"asdfghjkl",
            force_overflow=True,
            skip_slots=4,
            normalized_to_identity_cc_eos=True,
        )

        blocks = bt.get_consecutive_blocks(10, block_list_input=blocks, seed=b"asdfghjkl", force_overflow=True)

        blocks = bt.get_consecutive_blocks(
            1,
            block_list_input=blocks,
            seed=b"asdfghjkl",
            force_overflow=True,
            skip_slots=4,
            normalized_to_identity_icc_eos=True,
        )

        blocks = bt.get_consecutive_blocks(10, block_list_input=blocks, seed=b"asdfghjkl", force_overflow=True)

        blocks = bt.get_consecutive_blocks(
            1,
            block_list_input=blocks,
            seed=b"asdfghjkl",
            force_overflow=True,
            skip_slots=4,
            normalized_to_identity_cc_ip=True,
        )

        blocks = bt.get_consecutive_blocks(10, block_list_input=blocks, seed=b"asdfghjkl", force_overflow=True)

        blocks = bt.get_consecutive_blocks(
            1,
            block_list_input=blocks,
            seed=b"asdfghjkl",
            force_overflow=True,
            skip_slots=4,
            normalized_to_identity_cc_sp=True,
        )

        blocks = bt.get_consecutive_blocks(
            1, block_list_input=blocks, seed=b"asdfghjkl", force_overflow=True, skip_slots=4
        )

        blocks = bt.get_consecutive_blocks(10, block_list_input=blocks, seed=b"asdfghjkl", force_overflow=True)

        assert all(
            is_overflow_block(bt.constants, block.reward_chain_block.signage_point_index)
            for block in blocks[overflow_start:]
        )

        blocks = bt.get_consecutive_blocks(300, block_list_input=blocks, seed=b"asdfghjkl", force_overflow=False)

        header_cache, height_to_hash, sub_blocks, summaries = await load_blocks_dont_validate(blocks, bt.constants)
        wpf = WeightProofHandler(bt.constants, BlockchainMock(sub_blocks, header_cache, height_to_hash, summaries))
        wp = await wpf.get_proof_of_weight(blocks[-1].header_hash)
        assert wp is not None
        wpf = WeightProofHandler(bt.constants, BlockchainMock(sub_blocks, header_cache, height_to_hash, {}))
        valid, fork_point = wpf.validate_weight_proof_single_proc(wp)

        assert valid
        assert fork_point == 0

    @pytest.mark.anyio
    async def test_weight_proof1000(
        self, default_1000_blocks: list[FullBlock], blockchain_constants: ConsensusConstants
    ) -> None:
        blocks = default_1000_blocks
        header_cache, height_to_hash, sub_blocks, summaries = await load_blocks_dont_validate(
            blocks, blockchain_constants
        )
        wpf = WeightProofHandler(
            blockchain_constants, BlockchainMock(sub_blocks, header_cache, height_to_hash, summaries)
        )
        wp = await wpf.get_proof_of_weight(blocks[-1].header_hash)
        assert wp is not None
        wpf = WeightProofHandler(blockchain_constants, BlockchainMock(sub_blocks, header_cache, height_to_hash, {}))
        valid, fork_point = wpf.validate_weight_proof_single_proc(wp)

        assert valid
        assert fork_point == 0

    @pytest.mark.anyio
    async def test_weight_proof1000_pre_genesis_empty_slots(
        self, pre_genesis_empty_slots_1000_blocks: list[FullBlock], blockchain_constants: ConsensusConstants
    ) -> None:
        blocks = pre_genesis_empty_slots_1000_blocks
        header_cache, height_to_hash, sub_blocks, summaries = await load_blocks_dont_validate(
            blocks, blockchain_constants
        )

        wpf = WeightProofHandler(
            blockchain_constants, BlockchainMock(sub_blocks, header_cache, height_to_hash, summaries)
        )
        wp = await wpf.get_proof_of_weight(blocks[-1].header_hash)
        assert wp is not None
        wpf = WeightProofHandler(blockchain_constants, BlockchainMock(sub_blocks, header_cache, height_to_hash, {}))
        valid, fork_point = wpf.validate_weight_proof_single_proc(wp)

        assert valid
        assert fork_point == 0

    @pytest.mark.anyio
    async def test_weight_proof10000_blocks_compact(
        self, default_10000_blocks_compact: list[FullBlock], blockchain_constants: ConsensusConstants
    ) -> None:
        blocks = default_10000_blocks_compact
        header_cache, height_to_hash, sub_blocks, summaries = await load_blocks_dont_validate(
            blocks, blockchain_constants
        )
        wpf = WeightProofHandler(
            blockchain_constants, BlockchainMock(sub_blocks, header_cache, height_to_hash, summaries)
        )
        wp = await wpf.get_proof_of_weight(blocks[-1].header_hash)
        assert wp is not None
        wpf = WeightProofHandler(blockchain_constants, BlockchainMock(sub_blocks, header_cache, height_to_hash, {}))
        valid, fork_point = wpf.validate_weight_proof_single_proc(wp)

        assert valid
        assert fork_point == 0

    @pytest.mark.anyio
    async def test_weight_proof1000_partial_blocks_compact(
        self, bt: BlockTools, default_10000_blocks_compact: list[FullBlock]
    ) -> None:
        blocks = bt.get_consecutive_blocks(
            100,
            block_list_input=default_10000_blocks_compact,
            seed=b"asdfghjkl",
            normalized_to_identity_cc_ip=True,
            normalized_to_identity_cc_eos=True,
            normalized_to_identity_icc_eos=True,
        )
        header_cache, height_to_hash, sub_blocks, summaries = await load_blocks_dont_validate(blocks, bt.constants)
        wpf = WeightProofHandler(bt.constants, BlockchainMock(sub_blocks, header_cache, height_to_hash, summaries))
        wp = await wpf.get_proof_of_weight(blocks[-1].header_hash)
        assert wp is not None
        wpf = WeightProofHandler(bt.constants, BlockchainMock(sub_blocks, header_cache, height_to_hash, {}))
        valid, fork_point = wpf.validate_weight_proof_single_proc(wp)

        assert valid
        assert fork_point == 0

    @pytest.mark.anyio
    async def test_weight_proof10000(
        self, default_10000_blocks: list[FullBlock], blockchain_constants: ConsensusConstants
    ) -> None:
        blocks = default_10000_blocks
        header_cache, height_to_hash, sub_blocks, summaries = await load_blocks_dont_validate(
            blocks, blockchain_constants
        )
        wpf = WeightProofHandler(
            blockchain_constants, BlockchainMock(sub_blocks, header_cache, height_to_hash, summaries)
        )
        wp = await wpf.get_proof_of_weight(blocks[-1].header_hash)

        assert wp is not None
        wpf = WeightProofHandler(blockchain_constants, BlockchainMock(sub_blocks, {}, height_to_hash, {}))
        valid, fork_point = wpf.validate_weight_proof_single_proc(wp)

        assert valid
        assert fork_point == 0

    @pytest.mark.anyio
    async def test_check_num_of_samples(
        self, default_10000_blocks: list[FullBlock], blockchain_constants: ConsensusConstants
    ) -> None:
        blocks = default_10000_blocks
        header_cache, height_to_hash, sub_blocks, summaries = await load_blocks_dont_validate(
            blocks, blockchain_constants
        )
        wpf = WeightProofHandler(
            blockchain_constants, BlockchainMock(sub_blocks, header_cache, height_to_hash, summaries)
        )
        wp = await wpf.get_proof_of_weight(blocks[-1].header_hash)
        assert wp is not None
        curr = -1
        samples = 0
        for sub_epoch_segment in wp.sub_epoch_segments:
            if sub_epoch_segment.sub_epoch_n > curr:
                curr = sub_epoch_segment.sub_epoch_n
                samples += 1
        assert samples <= wpf.MAX_SAMPLES

    @pytest.mark.anyio
    async def test_weight_proof_extend_no_ses(
        self,
        default_1000_blocks: list[FullBlock],
        blockchain_constants: ConsensusConstants,
        priority_thread_pool: PriorityThreadPoolExecutor,
    ) -> None:
        blocks = default_1000_blocks
        header_cache, height_to_hash, sub_blocks, summaries = await load_blocks_dont_validate(
            blocks, blockchain_constants
        )
        last_ses_height = sorted(summaries.keys())[-1]
        wpf_synced = WeightProofHandler(
            blockchain_constants, BlockchainMock(sub_blocks, header_cache, height_to_hash, summaries)
        )
        wp = await wpf_synced.get_proof_of_weight(blocks[last_ses_height].header_hash)
        assert wp is not None
        # todo for each sampled sub epoch, validate number of segments
        wpf_not_synced = WeightProofHandler(
            constants=blockchain_constants,
            blockchain=BlockchainMock(sub_blocks, header_cache, height_to_hash, {}),
            pool=priority_thread_pool,
        )
        valid, fork_point, _ = await wpf_not_synced.validate_weight_proof(wp)
        assert valid
        assert fork_point == 0
        # extend proof with 100 blocks
        new_wp = await wpf_synced._create_proof_of_weight(blocks[-1].header_hash)
        assert new_wp is not None
        valid, fork_point, _ = await wpf_not_synced.validate_weight_proof(new_wp)
        assert valid
        assert fork_point == 0

    @pytest.mark.anyio
    async def test_weight_proof_extend_new_ses(
        self,
        default_1000_blocks: list[FullBlock],
        blockchain_constants: ConsensusConstants,
        priority_thread_pool: PriorityThreadPoolExecutor,
    ) -> None:
        blocks = default_1000_blocks
        header_cache, height_to_hash, sub_blocks, summaries = await load_blocks_dont_validate(
            blocks, blockchain_constants
        )
        # delete last summary
        last_ses_height = sorted(summaries.keys())[-1]
        last_ses = summaries[last_ses_height]
        del summaries[last_ses_height]
        wpf_synced = WeightProofHandler(
            blockchain_constants, BlockchainMock(sub_blocks, header_cache, height_to_hash, summaries)
        )
        wp = await wpf_synced.get_proof_of_weight(blocks[last_ses_height - 10].header_hash)
        assert wp is not None
        wpf_not_synced = WeightProofHandler(
            constants=blockchain_constants,
            blockchain=BlockchainMock(sub_blocks, header_cache, height_to_hash, {}),
            pool=priority_thread_pool,
        )
        valid, fork_point, _ = await wpf_not_synced.validate_weight_proof(wp)
        assert valid
        assert fork_point == 0
        # extend proof with 100 blocks
        wpf = WeightProofHandler(
            constants=blockchain_constants,
            blockchain=BlockchainMock(sub_blocks, header_cache, height_to_hash, summaries),
            pool=priority_thread_pool,
        )
        summaries[last_ses_height] = last_ses
        wpf_synced.blockchain = BlockchainMock(sub_blocks, header_cache, height_to_hash, summaries)
        new_wp = await wpf_synced._create_proof_of_weight(blocks[-1].header_hash)
        assert new_wp is not None
        valid, fork_point, _ = await wpf_not_synced.validate_weight_proof(new_wp)
        assert valid
        assert fork_point == 0
        wpf_synced.blockchain = BlockchainMock(sub_blocks, header_cache, height_to_hash, summaries)
        new_wp = await wpf_synced._create_proof_of_weight(blocks[last_ses_height].header_hash)
        assert new_wp is not None
        valid, fork_point, _ = await wpf_not_synced.validate_weight_proof(new_wp)
        assert valid
        assert fork_point == 0
        valid, fork_point, _ = await wpf.validate_weight_proof(new_wp)
        assert valid
        assert fork_point != 0

    @pytest.mark.anyio
    async def test_weight_proof_extend_multiple_ses(
        self,
        default_1000_blocks: list[FullBlock],
        blockchain_constants: ConsensusConstants,
        priority_thread_pool: PriorityThreadPoolExecutor,
    ) -> None:
        blocks = default_1000_blocks
        header_cache, height_to_hash, sub_blocks, summaries = await load_blocks_dont_validate(
            blocks, blockchain_constants
        )
        last_ses_height = sorted(summaries.keys())[-1]
        last_ses = summaries[last_ses_height]
        before_last_ses_height = sorted(summaries.keys())[-2]
        before_last_ses = summaries[before_last_ses_height]
        wpf = WeightProofHandler(
            blockchain_constants, BlockchainMock(sub_blocks, header_cache, height_to_hash, summaries)
        )
        wpf_verify = WeightProofHandler(
            constants=blockchain_constants,
            blockchain=BlockchainMock(sub_blocks, header_cache, height_to_hash, {}),
            pool=priority_thread_pool,
        )
        for x in range(10, -1, -1):
            wp = await wpf.get_proof_of_weight(blocks[before_last_ses_height - x].header_hash)
            assert wp is not None
            valid, fork_point, _ = await wpf_verify.validate_weight_proof(wp)
            assert valid
            assert fork_point == 0
        # extend proof with 100 blocks
        summaries[last_ses_height] = last_ses
        summaries[before_last_ses_height] = before_last_ses
        wpf = WeightProofHandler(
            constants=blockchain_constants,
            blockchain=BlockchainMock(sub_blocks, header_cache, height_to_hash, summaries),
            pool=priority_thread_pool,
        )
        new_wp = await wpf._create_proof_of_weight(blocks[-1].header_hash)
        assert new_wp is not None
        valid, fork_point, _ = await wpf.validate_weight_proof(new_wp)
        assert valid
        assert fork_point != 0

    def test_validate_pospace_rejects_overflow_at_idx_0(self) -> None:
        constants = DEFAULT_CONSTANTS
        overflow_spi = uint8(constants.NUM_SPS_SUB_SLOT - 1)
        overflow_sub_slot = SubSlotData(
            None,  # proof_of_space
            None,  # cc_signage_point
            None,  # cc_infusion_point
            None,  # icc_infusion_point
            None,  # cc_sp_vdf_info
            overflow_spi,  # signage_point_index
            None,  # cc_slot_end
            None,  # icc_slot_end
            None,  # cc_slot_end_info
            None,  # icc_slot_end_info
            None,  # cc_ip_vdf_info
            None,  # icc_ip_vdf_info
            None,  # total_iters
        )
        segment = SubEpochChallengeSegment(uint32(0), [overflow_sub_slot], None)
        result = _validate_pospace_impl(
            constants,
            segment,
            0,
            uint64(constants.DIFFICULTY_STARTING),
            None,
            True,
            uint32(0),
            uint32(0),
        )
        assert result is None

    @pytest.mark.anyio
    async def test_weight_proof_validation_challenge_at_segment_start(
        self, default_1000_blocks: list[FullBlock], blockchain_constants: ConsensusConstants
    ) -> None:
        """
        Validation must not crash when a segment's challenge block is the first
        sub-slot entry (first_idx == 0).

        In legitimately-constructed proofs, segment creation always places at
        least one slot-end entry before the challenge block (first_idx >= 1).
        A malicious peer could send a crafted proof where first_idx == 0; the
        old ``assert first_idx`` rejected this with an AssertionError instead
        of cleanly failing validation.
        """
        blocks = default_1000_blocks
        header_cache, height_to_hash, sub_blocks, summaries = await load_blocks_dont_validate(
            blocks, blockchain_constants
        )
        wpf = WeightProofHandler(
            blockchain_constants, BlockchainMock(sub_blocks, header_cache, height_to_hash, summaries)
        )
        wp = await wpf.get_proof_of_weight(blocks[-1].header_hash)
        assert wp is not None

        # Find the first segment of sub_epoch > 0 and strip the leading
        # slot-end entries so the challenge block lands at index 0.
        modified_segments = list(wp.sub_epoch_segments)
        target_found = False
        for i, seg in enumerate(modified_segments):
            if seg.sub_epoch_n > 0:
                challenge_idx = next(
                    (j for j, ssd in enumerate(seg.sub_slots) if ssd.cc_slot_end is None),
                    None,
                )
                if challenge_idx is not None and challenge_idx > 0:
                    new_sub_slots = list(seg.sub_slots[challenge_idx:])
                    assert new_sub_slots[0].cc_slot_end is None
                    modified_segments[i] = seg.replace(sub_slots=new_sub_slots)
                    target_found = True
                    break

        assert target_found, "No segment found with leading slot-end entries to strip"

        modified_wp = dataclasses.replace(wp, sub_epoch_segments=modified_segments)

        # Pre-fix: AssertionError in __get_rc_sub_slot crashes validation.
        # Post-fix: the malformed segment causes a hash mismatch, returning
        # (False, 0) cleanly.
        wpf_verify = WeightProofHandler(
            blockchain_constants, BlockchainMock(sub_blocks, header_cache, height_to_hash, {})
        )
        valid, _fork_point = wpf_verify.validate_weight_proof_single_proc(modified_wp)
        assert not valid

    @pytest.mark.anyio
    async def test_weight_proof_validation_no_challenge_block_in_segment(
        self, default_1000_blocks: list[FullBlock], blockchain_constants: ConsensusConstants
    ) -> None:
        """
        Validation returns False when a segment has no challenge block (every
        sub-slot has cc_slot_end set).
        """
        blocks = default_1000_blocks
        header_cache, height_to_hash, sub_blocks, summaries = await load_blocks_dont_validate(
            blocks, blockchain_constants
        )
        wpf = WeightProofHandler(
            blockchain_constants, BlockchainMock(sub_blocks, header_cache, height_to_hash, summaries)
        )
        wp = await wpf.get_proof_of_weight(blocks[-1].header_hash)
        assert wp is not None

        # Find the first segment of sub_epoch > 0, then replace the challenge
        # block entry (cc_slot_end is None) with a copy of the first slot-end
        # entry so that every sub-slot has cc_slot_end set.
        modified_segments = list(wp.sub_epoch_segments)
        target_found = False
        for i, seg in enumerate(modified_segments):
            if seg.sub_epoch_n > 0:
                slot_end_donor = next(ssd for ssd in seg.sub_slots if ssd.cc_slot_end is not None)
                new_sub_slots = [slot_end_donor if ssd.cc_slot_end is None else ssd for ssd in seg.sub_slots]
                assert all(ssd.cc_slot_end is not None for ssd in new_sub_slots)
                modified_segments[i] = seg.replace(sub_slots=new_sub_slots)
                target_found = True
                break

        assert target_found, "No segment found with a challenge block to replace"

        modified_wp = dataclasses.replace(wp, sub_epoch_segments=modified_segments)

        wpf_verify = WeightProofHandler(
            blockchain_constants, BlockchainMock(sub_blocks, header_cache, height_to_hash, {})
        )
        valid, _fork_point = wpf_verify.validate_weight_proof_single_proc(modified_wp)
        assert not valid

    @pytest.mark.anyio
    async def test_weight_proof_validation_missing_rc_slot_end_info(
        self, default_1000_blocks: list[FullBlock], blockchain_constants: ConsensusConstants
    ) -> None:
        """
        Validation returns False when a segment is missing rc_slot_end_info
        """
        blocks = default_1000_blocks
        header_cache, height_to_hash, sub_blocks, summaries = await load_blocks_dont_validate(
            blocks, blockchain_constants
        )
        wpf = WeightProofHandler(
            blockchain_constants, BlockchainMock(sub_blocks, header_cache, height_to_hash, summaries)
        )
        wp = await wpf.get_proof_of_weight(blocks[-1].header_hash)
        assert wp is not None

        # Find the first segment of sub_epoch > 0 and null out its
        # rc_slot_end_info so the post-loop guard fires.
        modified_segments = list(wp.sub_epoch_segments)
        target_found = False
        for i, seg in enumerate(modified_segments):
            if seg.sub_epoch_n > 0:
                modified_segments[i] = seg.replace(rc_slot_end_info=None)
                target_found = True
                break

        assert target_found, "No segment found with sub_epoch_n > 0"

        modified_wp = dataclasses.replace(wp, sub_epoch_segments=modified_segments)

        wpf_verify = WeightProofHandler(
            blockchain_constants, BlockchainMock(sub_blocks, header_cache, height_to_hash, {})
        )
        valid, _fork_point = wpf_verify.validate_weight_proof_single_proc(modified_wp)
        assert not valid
