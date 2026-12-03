from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from chia_rs import BlockRecord, ConsensusConstants, FullBlock
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint8, uint32, uint64, uint128

from chia._tests.conftest import ConsensusMode
from chia._tests.util.blockchain_mock import BlockchainMock
from chia._tests.weight_proof.test_weight_proof import (
    _block_required_iters,
    _height_dependent_compensation_constants,
    _pre_sp_tx_height,
    load_blocks_dont_validate,
)
from chia.consensus.default_constants import DEFAULT_CONSTANTS
from chia.consensus.pot_iterations import calculate_ip_iters
from chia.protocols import timelord_protocol
from chia.timelord import iters_from_block as iters_from_block_module
from chia.timelord import timelord as timelord_module
from chia.timelord.iters_from_block import iters_from_block
from chia.timelord.timelord import Timelord
from chia.timelord.timelord_service import TimelordService
from chia.timelord.timelord_state import LastState
from chia.timelord.types import Chain, IterationType
from chia.types.blockchain_format.classgroup import ClassgroupElement
from chia.types.blockchain_format.vdf import VDFInfo, VDFProof


@pytest.mark.anyio
async def test_timelord_has_no_server(timelord_service: TimelordService) -> None:
    timelord_server = timelord_service._node.server
    assert timelord_server.webserver is None


@pytest.mark.limit_consensus_modes(
    allowed=[ConsensusMode.HARD_FORK_3_0, ConsensusMode.HARD_FORK_3_0_AFTER_PHASE_OUT],
    reason="needs a fixture containing V2 proofs",
)
def test_iters_from_block_validates_v2_pospace_height_agnostically(
    default_400_blocks: list[FullBlock],
    blockchain_constants: ConsensusConstants,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_block = next(
        block for block in default_400_blocks if block.reward_chain_block.proof_of_space.version == 1
    ).reward_chain_block
    captured_kwargs: dict[str, object] = {}

    def capture_validate_pospace(*args: object, **kwargs: object) -> uint64:
        captured_kwargs.update(kwargs)
        return uint64(1)

    monkeypatch.setattr(iters_from_block_module, "validate_pospace_and_get_required_iters", capture_validate_pospace)

    iters_from_block(
        blockchain_constants,
        target_block,
        blockchain_constants.SUB_SLOT_ITERS_STARTING,
        blockchain_constants.DIFFICULTY_STARTING,
        target_block.height,
        uint32(0),
    )

    assert captured_kwargs["height_agnostic"] is True


def _difficulty(block_records: dict[bytes32, BlockRecord], block: FullBlock) -> uint64:
    return uint64(block_records[block.header_hash].weight - block_records[block.prev_header_hash].weight)


def _new_peak_timelord(
    block: FullBlock, block_records: dict[bytes32, BlockRecord]
) -> timelord_protocol.NewPeakTimelord:
    block_record = block_records[block.header_hash]
    return timelord_protocol.NewPeakTimelord(
        block.reward_chain_block,
        _difficulty(block_records, block),
        block_record.deficit,
        block_record.sub_slot_iters,
        None,
        [],
        uint128(0),
        False,
    )


def _is_capped_v2_strength(block: FullBlock, constants: ConsensusConstants) -> bool:
    proof_of_space = block.reward_chain_block.proof_of_space
    return proof_of_space.version == 1 and proof_of_space.param().strength_v2 == constants.MIN_PLOT_STRENGTH


@pytest.mark.anyio
@pytest.mark.limit_consensus_modes(
    allowed=[ConsensusMode.HARD_FORK_3_0, ConsensusMode.HARD_FORK_3_0_AFTER_PHASE_OUT],
    reason="needs a fixture containing V2 proofs",
)
async def test_peak_last_ip_ignores_filter_reduction_at_peak_height(
    default_400_blocks: list[FullBlock],
    blockchain_constants: ConsensusConstants,
) -> None:
    blocks = default_400_blocks
    header_cache, height_to_hash, block_records, summaries = await load_blocks_dont_validate(
        blocks, blockchain_constants
    )
    blockchain = BlockchainMock(block_records, header_cache, height_to_hash, summaries)
    peak = next(
        block
        for block in reversed(blocks)
        if block.is_transaction_block() and _is_capped_v2_strength(block, blockchain_constants)
    )
    peak_record = block_records[peak.header_hash]
    # The peak's pre-SP transaction block is before the reduction, so its compensation is unchanged.
    constants = _height_dependent_compensation_constants(blockchain_constants, peak.height)
    rcb = peak.reward_chain_block
    exact_required_iters = _block_required_iters(
        constants,
        blockchain,
        peak,
        _difficulty(block_records, peak),
        _pre_sp_tx_height(constants, blockchain, peak),
    )
    exact_ip_iters = calculate_ip_iters(
        constants, peak_record.sub_slot_iters, rcb.signage_point_index, exact_required_iters
    )
    assert rcb.challenge_chain_ip_vdf.number_of_iterations == exact_ip_iters
    _, ip_iters_after_reduction = iters_from_block(
        constants,
        rcb,
        peak_record.sub_slot_iters,
        _difficulty(block_records, peak),
        peak.height,
        peak.height,
    )
    assert ip_iters_after_reduction != rcb.challenge_chain_ip_vdf.number_of_iterations

    last_state = LastState(constants)
    last_state.set_state(_new_peak_timelord(peak, block_records))

    assert last_state.get_last_ip() == exact_ip_iters


@pytest.mark.anyio
@pytest.mark.limit_consensus_modes(
    allowed=[ConsensusMode.HARD_FORK_3_0, ConsensusMode.HARD_FORK_3_0_AFTER_PHASE_OUT],
    reason="needs a fixture containing V2 proofs",
)
async def test_check_for_new_ip_uses_last_tx_height_for_v2_compensation(
    default_400_blocks: list[FullBlock],
    blockchain_constants: ConsensusConstants,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blocks = default_400_blocks
    header_cache, height_to_hash, block_records, summaries = await load_blocks_dont_validate(
        blocks, blockchain_constants
    )
    blockchain = BlockchainMock(block_records, header_cache, height_to_hash, summaries)
    # Every block after genesis is after the filter reduction.
    constants = _height_dependent_compensation_constants(blockchain_constants, 1)

    def ip_iters_at(block: FullBlock, pre_sp_tx_height: uint32) -> uint64:
        required_iters = _block_required_iters(
            constants, blockchain, block, _difficulty(block_records, block), pre_sp_tx_height
        )
        return calculate_ip_iters(
            constants,
            block_records[block.header_hash].sub_slot_iters,
            block.reward_chain_block.signage_point_index,
            required_iters,
        )

    def prev_ip_iters(block: FullBlock) -> uint64:
        return block_records[block.prev_header_hash].ip_iters(constants)

    # The block must stay after the previous infusion in the same sub-slot with the reduced
    # iterations, and its ip_iters must depend on the filter era.
    block = next(
        block
        for block in reversed(blocks)
        if _is_capped_v2_strength(block, blockchain_constants)
        and len(block.finished_sub_slots) == 0
        and block.height > 10
        and ip_iters_at(block, _pre_sp_tx_height(constants, blockchain, block)) > prev_ip_iters(block)
        and ip_iters_at(block, _pre_sp_tx_height(constants, blockchain, block)) != ip_iters_at(block, uint32(0))
    )
    block_record = block_records[block.header_hash]
    prev = blocks[block.height - 1]
    assert block_record.sub_slot_iters == block_records[prev.header_hash].sub_slot_iters
    difficulty = _difficulty(block_records, block)
    assert difficulty == _difficulty(block_records, prev)
    expected_ip_iters = ip_iters_at(block, _pre_sp_tx_height(constants, blockchain, block))

    timelord = Timelord(tmp_path, _minimal_timelord_config(), constants)
    timelord.last_state = LastState(constants)
    # A running timelord learns the last transaction block height from earlier peaks.
    last_tx_block = next(b for b in reversed(blocks[: prev.height + 1]) if b.is_transaction_block())
    if last_tx_block.height != prev.height:
        timelord.last_state.set_state(_new_peak_timelord(last_tx_block, block_records))
    timelord.last_state.set_state(_new_peak_timelord(prev, block_records))
    assert timelord.last_state.get_last_tx_height() == last_tx_block.height
    timelord.unfinished_blocks = [
        timelord_protocol.NewUnfinishedBlockTimelord(
            block.reward_chain_block.get_unfinished(),
            difficulty,
            block_record.sub_slot_iters,
            block.foliage,
            None,
            bytes32.zeros,
            None,
        )
    ]
    iteration = uint64(expected_ip_iters - timelord.last_state.get_last_ip())
    timelord.iteration_to_proof_type[iteration] = IterationType.INFUSION_POINT
    chains = [Chain.CHALLENGE_CHAIN, Chain.REWARD_CHAIN]
    if timelord.last_state.get_challenge(Chain.INFUSED_CHALLENGE_CHAIN) is not None:
        chains.append(Chain.INFUSED_CHALLENGE_CHAIN)
    # The reward chain proofs use an outdated challenge, so a matched block stops before any infusion.
    timelord.proofs_finished = [
        (
            chain,
            VDFInfo(bytes32.zeros, iteration, ClassgroupElement.get_default_element()),
            VDFProof(uint8(0), b"", False),
            timelord.num_resets,
        )
        for chain in chains
    ]

    ip_iters_by_block: list[uint64] = []

    def record_iters_from_block(*args: Any, **kwargs: Any) -> tuple[uint64, uint64]:
        sp_iters, ip_iters = iters_from_block(*args, **kwargs)
        ip_iters_by_block.append(ip_iters)
        return sp_iters, ip_iters

    monkeypatch.setattr(timelord_module, "iters_from_block", record_iters_from_block)

    await timelord._check_for_new_ip(iteration)

    assert ip_iters_by_block == [expected_ip_iters]


class _NullTransport(asyncio.Transport):
    _closing = False

    def write(self, data: bytes) -> None:
        pass

    def close(self) -> None:
        self._closing = True

    def is_closing(self) -> bool:
        return self._closing


def _make_null_writer() -> asyncio.StreamWriter:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    protocol = asyncio.StreamReaderProtocol(reader, loop=loop)
    return asyncio.StreamWriter(_NullTransport(), protocol, reader, loop)


@pytest.mark.anyio
async def test_invalid_vdf_proof_is_ignored_in_process_communication(
    timelord_service: TimelordService, monkeypatch: pytest.MonkeyPatch
) -> None:
    timelord = timelord_service._node
    chain = Chain.CHALLENGE_CHAIN
    challenge = bytes32.zeros
    initial_form = ClassgroupElement.get_default_element()
    timelord.chain_start_time[chain] = time.time()

    state_changed_calls: list[object] = []
    monkeypatch.setattr(timelord_module, "validate_vdf", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(timelord, "state_changed", lambda *args, **kwargs: state_changed_calls.append((args, kwargs)))

    iterations_needed = uint64(10)
    y_bytes = initial_form.data
    witness_type = 0
    proof_bytes = b"\x01\x02"
    proof_payload = (
        int(iterations_needed).to_bytes(8, "big", signed=True)
        + len(y_bytes).to_bytes(8, "big", signed=True)
        + y_bytes
        + bytes([witness_type])
        + proof_bytes
    )
    encoded_payload = proof_payload.hex().encode()

    reader = asyncio.StreamReader()
    reader.feed_data(b"OK")
    reader.feed_data(len(encoded_payload).to_bytes(4, "big"))
    reader.feed_data(encoded_payload)
    reader.feed_data(b"STOP")
    reader.feed_eof()

    writer = _make_null_writer()
    await timelord._do_process_communication(chain, challenge, initial_form, "127.0.0.1", reader, writer, proof_label=1)
    writer.close()

    assert timelord.proofs_finished == []
    assert state_changed_calls == []


def _make_mock_writer(ip: str = "127.0.0.1") -> MagicMock:
    writer = MagicMock(spec=asyncio.StreamWriter)
    writer.get_extra_info.return_value = (ip, 12345)
    writer.close = MagicMock()
    writer.wait_closed = AsyncMock()
    return writer


def _make_timelord_stub(ip_whitelist: list[str]) -> Timelord:
    with patch.object(Timelord, "__init__", lambda self, *a, **kw: None):
        tl = Timelord.__new__(Timelord)
    tl.free_clients = []
    tl.max_free_clients = 10
    tl.ip_whitelist = ip_whitelist
    tl.lock = asyncio.Lock()
    return tl


class TestHandleClient:
    @pytest.mark.anyio
    async def test_non_whitelisted_ip_is_rejected_and_closed(self) -> None:
        tl = _make_timelord_stub(ip_whitelist=["127.0.0.1"])
        reader = MagicMock(spec=asyncio.StreamReader)
        writer = _make_mock_writer(ip="10.0.0.99")

        await tl._handle_client(reader, writer)

        assert len(tl.free_clients) == 0
        writer.close.assert_called_once()
        writer.wait_closed.assert_awaited_once()

    @pytest.mark.anyio
    async def test_whitelisted_ip_is_accepted(self) -> None:
        tl = _make_timelord_stub(ip_whitelist=["127.0.0.1"])
        reader = MagicMock(spec=asyncio.StreamReader)
        writer = _make_mock_writer(ip="127.0.0.1")

        await tl._handle_client(reader, writer)

        assert len(tl.free_clients) == 1
        assert tl.free_clients[0] == ("127.0.0.1", reader, writer)
        writer.close.assert_not_called()

    @pytest.mark.anyio
    async def test_excess_clients_beyond_cap_are_rejected(self) -> None:
        tl = _make_timelord_stub(ip_whitelist=["127.0.0.1"])
        tl.max_free_clients = 3

        for _ in range(3):
            reader = MagicMock(spec=asyncio.StreamReader)
            writer = _make_mock_writer(ip="127.0.0.1")
            await tl._handle_client(reader, writer)

        assert len(tl.free_clients) == 3

        overflow_reader = MagicMock(spec=asyncio.StreamReader)
        overflow_writer = _make_mock_writer(ip="127.0.0.1")
        await tl._handle_client(overflow_reader, overflow_writer)

        assert len(tl.free_clients) == 3
        overflow_writer.close.assert_called_once()
        overflow_writer.wait_closed.assert_awaited_once()


def _minimal_timelord_config(**overrides: object) -> dict[str, Any]:
    config: dict[str, Any] = {"vdf_clients": {"ip": ["127.0.0.1"]}}
    config.update(overrides)
    return config


def test_inactivity_timeout_defaults_to_60(tmp_path: Path) -> None:
    tl = Timelord(tmp_path, _minimal_timelord_config(), DEFAULT_CONSTANTS)
    assert tl.max_allowed_inactivity_time == 60


def test_inactivity_timeout_reads_config(tmp_path: Path) -> None:
    tl = Timelord(tmp_path, _minimal_timelord_config(max_allowed_inactivity_time=600), DEFAULT_CONSTANTS)
    assert tl.max_allowed_inactivity_time == 600


def test_restore_inactivity_timeout_rereads_config(tmp_path: Path) -> None:
    tl = Timelord(tmp_path, _minimal_timelord_config(max_allowed_inactivity_time=600), DEFAULT_CONSTANTS)
    tl.max_allowed_inactivity_time = 1200
    tl.restore_inactivity_timeout()
    assert tl.max_allowed_inactivity_time == 600


@pytest.mark.anyio
async def test_inactivity_reset_disabled_when_configured_zero(tmp_path: Path) -> None:
    tl = Timelord(tmp_path, _minimal_timelord_config(max_allowed_inactivity_time=0), DEFAULT_CONSTANTS)
    tl.last_active_time = time.time() - 10_000
    with patch.object(tl, "_reset_chains", new_callable=AsyncMock) as reset:
        await tl._maybe_reset_for_inactivity()
    reset.assert_not_called()


@pytest.mark.anyio
async def test_inactivity_reset_uses_configured_threshold(tmp_path: Path) -> None:
    tl = Timelord(tmp_path, _minimal_timelord_config(max_allowed_inactivity_time=600), DEFAULT_CONSTANTS)
    tl.vdf_failure_time = 0

    tl.last_active_time = time.time() - 61
    with patch.object(tl, "_reset_chains", new_callable=AsyncMock) as reset:
        await tl._maybe_reset_for_inactivity()
    reset.assert_not_called()

    tl.last_active_time = time.time() - 601
    with patch.object(tl, "_reset_chains", new_callable=AsyncMock) as reset:
        await tl._maybe_reset_for_inactivity()
    reset.assert_awaited_once()
    assert tl.max_allowed_inactivity_time == 1200
