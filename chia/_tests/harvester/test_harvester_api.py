from __future__ import annotations

import random
from collections.abc import AsyncGenerator, Generator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from chia_rs import ConsensusConstants, FullBlock, PartialProof, ProofOfSpace
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint8, uint16, uint32, uint64
from packaging.version import Version

from chia._tests.conftest import ConsensusMode, HarvesterFarmerEnvironment
from chia._tests.plotting.util import get_test_plots
from chia._tests.util.time_out_assert import time_out_assert
from chia.consensus.default_constants import DEFAULT_CONSTANTS
from chia.harvester.harvester_api import HarvesterAPI
from chia.plotting.prover import V1Prover, V2Prover, V2Quality
from chia.plotting.util import PlotInfo
from chia.protocols import farmer_protocol, harvester_protocol
from chia.protocols.harvester_protocol import PoolDifficulty
from chia.protocols.protocol_message_types import ProtocolMessageTypes
from chia.server.ws_connection import WSChiaConnection


@dataclass
class HarvesterTestEnvironment:
    """Test environment with real plots loaded for harvester testing."""

    harvester_api: HarvesterAPI
    plot_info: PlotInfo
    plot_path: Path


@pytest.fixture(scope="function")
async def harvester_environment(
    harvester_farmer_environment: HarvesterFarmerEnvironment,
) -> AsyncGenerator[HarvesterTestEnvironment, None]:
    """Create a test environment with real plots loaded."""
    _, _, harvester_service, _, _ = harvester_farmer_environment
    harvester_api = harvester_service._server.api
    assert isinstance(harvester_api, HarvesterAPI)
    test_plots = get_test_plots()
    assert len(test_plots) > 0, "no test plots available"
    plot_manager = harvester_api.harvester.plot_manager
    plot_manager.start_refreshing()
    await time_out_assert(10, lambda: len(plot_manager.plots) > 0, True)
    plot_path, plot_info = next(iter(plot_manager.plots.items()))
    yield HarvesterTestEnvironment(harvester_api, plot_info, plot_path)
    plot_manager.stop_refreshing()


@pytest.mark.parametrize(
    "protocol_version,expected_message_type",
    [
        (Version("0.0.37"), ProtocolMessageTypes.respond_plots),
        (Version("0.0.39"), ProtocolMessageTypes.respond_plots2),
    ],
)
@pytest.mark.anyio
async def test_request_plots_uses_plot_serialization_for_farmer_protocol(
    harvester_environment: HarvesterTestEnvironment,
    seeded_random: random.Random,
    protocol_version: Version,
    expected_message_type: ProtocolMessageTypes,
) -> None:
    peer = MagicMock(spec=WSChiaConnection)
    peer.protocol_version = protocol_version
    peer.peer_node_id = bytes32.random(seeded_random)

    response = await harvester_environment.harvester_api.request_plots(harvester_protocol.RequestPlots(), peer)

    assert response.type == expected_message_type.value


def signage_point_from_block(
    block: FullBlock, constants: ConsensusConstants
) -> harvester_protocol.NewSignagePointHarvester2:
    sp_index = block.reward_chain_block.signage_point_index
    challenge_hash = block.reward_chain_block.pos_ss_cc_challenge_hash
    sp_hash = (
        block.reward_chain_block.reward_chain_sp_vdf.output.get_hash()
        if block.reward_chain_block.reward_chain_sp_vdf
        else challenge_hash
    )
    return harvester_protocol.NewSignagePointHarvester2(
        challenge_hash=challenge_hash,
        difficulty=uint64(constants.DIFFICULTY_STARTING),
        sub_slot_iters=uint64(constants.SUB_SLOT_ITERS_STARTING),
        signage_point_index=sp_index,
        sp_hash=sp_hash,
        pool_difficulties=[],
        peak_height=block.height,
        last_tx_height=block.height,
        filter_challenge=challenge_hash,  # Use challenge_hash as fallback for tests
    )


def create_test_setup(
    harvester_environment: HarvesterTestEnvironment,
    default_400_blocks: list[FullBlock],
    blockchain_constants: ConsensusConstants,
) -> tuple[HarvesterTestEnvironment, harvester_protocol.NewSignagePointHarvester2, MagicMock]:
    env = harvester_environment
    block = default_400_blocks[2]
    new_challenge = signage_point_from_block(block, blockchain_constants)
    mock_peer = MagicMock(spec=WSChiaConnection)
    mock_peer.protocol_version = harvester_protocol.FARMING_INFO2_VERSION
    return env, new_challenge, mock_peer


@pytest.mark.parametrize(
    "relative_height,strength,expected",
    [
        (0, 8, True),
        (0, 9, False),
        (10_101_000, 9, True),
        (10_101_000, 10, False),
    ],
)
def test_v2_plot_strength_gate(relative_height: int, strength: int, expected: bool) -> None:
    constants = DEFAULT_CONSTANTS.replace(HARD_FORK2_HEIGHT=uint32(1_000_000))
    api = HarvesterAPI(MagicMock())
    api.harvester.constants = constants
    plot_info = MagicMock(spec=PlotInfo)
    inner_prover = MagicMock()
    inner_prover.get_strength.return_value = uint8(strength)
    inner_prover.get_meta_group.return_value = uint8(0)
    inner_prover.plot_group_id.return_value = bytes32.zeros
    plot_info.prover = V2Prover(inner_prover)
    challenge = MagicMock(spec=harvester_protocol.NewSignagePointHarvester2)
    challenge.last_tx_height = uint32(constants.HARD_FORK2_HEIGHT + relative_height)
    challenge.filter_challenge = bytes32.zeros
    challenge.signage_point_index = uint8(0)

    with patch("chia.harvester.harvester_api.passes_plot_filter_v2", return_value=True) as plot_filter:
        assert api._plot_passes_filter(plot_info, challenge) == expected
        assert plot_filter.called == expected


@contextmanager
def mock_successful_proof(plot_info: PlotInfo) -> Generator[None, None, None]:
    if isinstance(plot_info.prover, V1Prover):
        with patch.object(plot_info.prover, "get_full_proof") as mock_get_proof:
            mock_proof = MagicMock(spec=ProofOfSpace)
            mock_get_proof.return_value = mock_proof, None
            yield
    elif isinstance(plot_info.prover, V2Prover):
        with patch.object(plot_info.prover, "get_qualities_for_challenge") as mock_get_proof:
            mock_get_proof.return_value = [V2Quality(PartialProof([uint64(1)] * 16), uint16(0), uint8(2))]
            yield


def get_farming_info_messages(mock_peer: MagicMock, message_type: ProtocolMessageTypes) -> list[bytes]:
    return [call[0][0].data for call in mock_peer.send_message.call_args_list if call[0][0].type == message_type.value]


def assert_farming_info_sent(mock_peer: MagicMock) -> None:
    mock_peer.send_message.assert_called()
    assert len(get_farming_info_messages(mock_peer, ProtocolMessageTypes.farming_info2)) == 1
    assert get_farming_info_messages(mock_peer, ProtocolMessageTypes.farming_info) == []


def count_v1_plots(env: HarvesterTestEnvironment) -> int:
    plots = env.harvester_api.harvester.plot_manager.plots.values()
    return sum(1 for plot_info in plots if isinstance(plot_info.prover, V1Prover))


# Before hard fork 2 only v1 plots can pass the filter
@pytest.mark.anyio
@pytest.mark.limit_consensus_modes(allowed=[ConsensusMode.PLAIN])
async def test_farming_info_reports_v1_and_v2_counts_to_new_farmers(
    harvester_environment: HarvesterTestEnvironment,
    default_400_blocks: list[FullBlock],
    blockchain_constants: ConsensusConstants,
) -> None:
    env, new_challenge, mock_peer = create_test_setup(harvester_environment, default_400_blocks, blockchain_constants)
    plot_count = len(env.harvester_api.harvester.plot_manager.plots)
    v1_plot_count = count_v1_plots(env)
    assert v1_plot_count > 0
    with patch.object(env.harvester_api, "_plot_passes_filter", return_value=True):
        await env.harvester_api.new_signage_point_harvester(new_challenge, mock_peer)

    [data] = get_farming_info_messages(mock_peer, ProtocolMessageTypes.farming_info2)
    farming_info = farmer_protocol.FarmingInfo2.from_bytes(data)
    assert farming_info.passed == v1_plot_count
    assert farming_info.passed_v1 == v1_plot_count
    assert farming_info.passed_v2 == 0
    assert farming_info.qualities_v2 == 0
    assert farming_info.total_plots == plot_count
    assert get_farming_info_messages(mock_peer, ProtocolMessageTypes.farming_info) == []


@pytest.mark.anyio
@pytest.mark.limit_consensus_modes(allowed=[ConsensusMode.PLAIN])
async def test_farming_info_reports_combined_counts_to_old_farmers(
    harvester_environment: HarvesterTestEnvironment,
    default_400_blocks: list[FullBlock],
    blockchain_constants: ConsensusConstants,
) -> None:
    env, new_challenge, mock_peer = create_test_setup(harvester_environment, default_400_blocks, blockchain_constants)
    mock_peer.protocol_version = Version("0.0.39")
    plot_count = len(env.harvester_api.harvester.plot_manager.plots)
    with patch.object(env.harvester_api, "_plot_passes_filter", return_value=True):
        await env.harvester_api.new_signage_point_harvester(new_challenge, mock_peer)

    [data] = get_farming_info_messages(mock_peer, ProtocolMessageTypes.farming_info)
    farming_info = farmer_protocol.FarmingInfo.from_bytes(data)
    assert farming_info.passed == count_v1_plots(env)
    assert farming_info.total_plots == plot_count
    assert get_farming_info_messages(mock_peer, ProtocolMessageTypes.farming_info2) == []


@pytest.mark.anyio
async def test_new_signage_point_harvester(
    harvester_environment: HarvesterTestEnvironment,
    default_400_blocks: list[FullBlock],
    blockchain_constants: ConsensusConstants,
) -> None:
    env, new_challenge, mock_peer = create_test_setup(harvester_environment, default_400_blocks, blockchain_constants)
    with mock_successful_proof(env.plot_info):
        await env.harvester_api.new_signage_point_harvester(new_challenge, mock_peer)
    assert_farming_info_sent(mock_peer)


@pytest.mark.anyio
@pytest.mark.limit_consensus_modes(allowed=[ConsensusMode.HARD_FORK_2_0])
async def test_v2_partial_proof_path_supports_per_quality_signature_identifier(
    harvester_environment: HarvesterTestEnvironment,
    default_400_blocks: list[FullBlock],
    blockchain_constants: ConsensusConstants,
) -> None:
    env, new_challenge, mock_peer = create_test_setup(harvester_environment, default_400_blocks, blockchain_constants)
    new_challenge = replace(new_challenge, last_tx_height=blockchain_constants.HARD_FORK2_HEIGHT)
    plot_id = bytes32(b"v2" * 16)
    plot_manager = env.harvester_api.harvester.plot_manager
    plot_manager.stop_refreshing()
    with plot_manager:
        original_plots = plot_manager.plots.copy()
        plot_info = plot_manager.plots[env.plot_path]
        original_prover = plot_info.prover
    inner_prover = MagicMock()
    inner_prover.plot_group_id.return_value = plot_id
    inner_prover.get_meta_group.return_value = uint8(0)
    inner_prover.get_strength.return_value = uint8(2)
    inner_prover.get_memo.return_value = original_prover.get_memo()
    inner_prover.get_qualities_for_challenge.return_value = [
        SimpleNamespace(chain=PartialProof([uint64(1)] * 16), plot_index=uint16(0))
    ]
    plot_info.prover = V2Prover(inner_prover)
    with plot_manager:
        plot_manager.plots.clear()
        plot_manager.plots[env.plot_path] = plot_info

    try:
        with (
            patch.object(env.harvester_api, "_plot_passes_filter", return_value=True),
            patch("chia.harvester.harvester_api.calculate_iterations_quality", return_value=uint64(0)),
        ):
            await env.harvester_api.new_signage_point_harvester(new_challenge, mock_peer)

        partial_proof_messages = [
            call[0][0]
            for call in mock_peer.send_message.call_args_list
            if call[0][0].type == ProtocolMessageTypes.partial_proofs.value
        ]
        assert len(partial_proof_messages) == 1
        [farming_info_data] = get_farming_info_messages(mock_peer, ProtocolMessageTypes.farming_info2)
        farming_info = farmer_protocol.FarmingInfo2.from_bytes(farming_info_data)
        assert farming_info.passed == 1
        assert farming_info.passed_v1 == 0
        assert farming_info.passed_v2 == 1
        assert farming_info.proofs == 0
        assert farming_info.qualities_v2 == 1
        partial_proofs = harvester_protocol.PartialProofsData.from_bytes(partial_proof_messages[0].data)
        assert partial_proofs.plot_identifier == str(env.plot_path.resolve())
        quality_string = partial_proofs.partial_proofs[0].get_string(partial_proofs.strength)
        plot_identifier = quality_string.hex() + partial_proofs.plot_identifier

        response = await env.harvester_api.request_signatures(
            harvester_protocol.RequestSignatures(
                plot_identifier=plot_identifier,
                challenge_hash=partial_proofs.challenge_hash,
                sp_hash=partial_proofs.sp_hash,
                messages=[bytes32.zeros],
                message_data=None,
                rc_block_unfinished=None,
            )
        )

        assert response is not None
    finally:
        plot_info.prover = original_prover
        with plot_manager:
            plot_manager.plots.clear()
            plot_manager.plots.update(original_plots)


@pytest.mark.anyio
async def test_new_signage_point_harvester_pool_difficulty(
    harvester_environment: HarvesterTestEnvironment,
    default_400_blocks: list[FullBlock],
    blockchain_constants: ConsensusConstants,
) -> None:
    env, new_challenge, mock_peer = create_test_setup(harvester_environment, default_400_blocks, blockchain_constants)
    pool_puzzle_hash = bytes32(b"pool" + b"0" * 28)
    env.plot_info.pool_contract_puzzle_hash = pool_puzzle_hash
    pool_difficulty = PoolDifficulty(
        pool_contract_puzzle_hash=pool_puzzle_hash,
        difficulty=uint64(500),
        sub_slot_iters=uint64(67108864),
    )

    new_challenge = harvester_protocol.NewSignagePointHarvester2(
        challenge_hash=new_challenge.challenge_hash,
        difficulty=new_challenge.difficulty,
        sub_slot_iters=new_challenge.sub_slot_iters,
        signage_point_index=new_challenge.signage_point_index,
        sp_hash=new_challenge.sp_hash,
        pool_difficulties=[pool_difficulty],  # add pool difficulty
        peak_height=new_challenge.peak_height,
        last_tx_height=new_challenge.last_tx_height,
        filter_challenge=new_challenge.filter_challenge,
    )

    with mock_successful_proof(env.plot_info):
        await env.harvester_api.new_signage_point_harvester(new_challenge, mock_peer)

    assert_farming_info_sent(mock_peer)


@pytest.mark.anyio
async def test_new_signage_point_harvester_prover_error(
    harvester_environment: HarvesterTestEnvironment,
    default_400_blocks: list[FullBlock],
    blockchain_constants: ConsensusConstants,
) -> None:
    env, new_challenge, mock_peer = create_test_setup(harvester_environment, default_400_blocks, blockchain_constants)
    with patch.object(env.plot_info.prover, "get_qualities_for_challenge", side_effect=RuntimeError("test error")):
        # should not raise exception, should handle error gracefully
        await env.harvester_api.new_signage_point_harvester(new_challenge, mock_peer)
