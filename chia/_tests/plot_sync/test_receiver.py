from __future__ import annotations

import dataclasses
import logging
import random
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, Mock

import pytest
from chia_rs import G1Element, PlotParam
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint8, uint16, uint32, uint64
from packaging.version import Version

from chia._tests.plot_sync.util import get_dummy_connection
from chia.apis.farmer_stub import FarmerApiStub
from chia.consensus.default_constants import DEFAULT_CONSTANTS
from chia.consensus.pos_quality import UI_ACTUAL_SPACE_CONSTANT_FACTOR, _expected_plot_size
from chia.farmer.farmer_api import FarmerAPI
from chia.harvester.harvester import Harvester
from chia.harvester.harvester_api import HarvesterAPI
from chia.plot_sync.delta import Delta
from chia.plot_sync.receiver import Receiver, Sync, get_list_or_len
from chia.plot_sync.sender import Sender, _convert_plot_info_list, _convert_plot_info_list2
from chia.plot_sync.util import ErrorCodes, State
from chia.plotting.prover import V1Prover, V2Prover
from chia.plotting.util import HarvestingMode, PlotInfo
from chia.protocols.harvester_protocol import (
    Plot,
    Plot2,
    PlotSyncDone,
    PlotSyncIdentifier,
    PlotSyncPathList,
    PlotSyncPlotList2,
    PlotSyncResponse,
    PlotSyncStart,
    RequestPlots,
    RespondPlots,
    RespondPlots2,
)
from chia.protocols.outbound_message import NodeType
from chia.protocols.protocol_message_types import ProtocolMessageTypes
from chia.util.streamable import _T_Streamable

log = logging.getLogger(__name__)

next_message_id = uint64(0)


def assert_default_values(receiver: Receiver) -> None:
    assert receiver.current_sync() == Sync()
    assert receiver.last_sync() == Sync()
    assert receiver.plots() == {}
    assert receiver.invalid() == []
    assert receiver.keys_missing() == []
    assert receiver.duplicates() == []
    assert receiver.total_plot_size() == 0
    assert receiver.total_effective_plot_size() == 0
    assert receiver.total_effective_plot_size_v1() == 0
    assert receiver.total_effective_plot_size_v2() == 0
    assert receiver.harvesting_mode() is None


async def dummy_callback(_: bytes32, __: Delta) -> None:
    pass


@pytest.mark.anyio
@pytest.mark.parametrize("group_size", [1, 8])
@pytest.mark.parametrize("version", ["0.0.37", "0.0.39"])
async def test_group_inventory_and_effective_space(tmp_path: Path, group_size: int, version: str) -> None:
    plot_infos: list[PlotInfo] = []
    for v2 in [False, True]:
        prover = Mock(spec=V2Prover if v2 else V1Prover)
        prover.get_filename.return_value = str(tmp_path / ("group.gplot" if v2 else "v1.plot"))
        prover.get_id.return_value = bytes32.zeros
        prover.get_compression_level.return_value = None if not v2 and version == "0.0.37" else uint8(0)
        if v2:
            prover.get_strength.return_value = uint8(3)
            prover.get_meta_group.return_value = uint8(5)
            prover.get_group_size.return_value = uint16(group_size)
        else:
            prover.get_param.return_value = PlotParam.make_v1(uint8(32))
        plot_infos.append(PlotInfo(prover, None, bytes32.zeros, G1Element(), 100, 0))

    harvester = Mock(spec=Harvester)
    harvester.log = log
    harvester.plot_manager = MagicMock()
    harvester.plot_manager.plots = {Path(plot.prover.get_filename()): plot for plot in plot_infos}
    harvester.plot_manager.failed_to_open_filenames = {}
    harvester.plot_manager.no_key_filenames = set()
    harvester.get_plots.side_effect = lambda: Harvester.get_plots(harvester)
    plots, _, _ = harvester.get_plots()
    assert [plot["group_size"] for plot in plots] == [None, group_size]

    peer = Mock(protocol_version=Version(version), connection_type=NodeType.FARMER)
    response = await HarvesterAPI(harvester).request_plots(RequestPlots(), peer)
    inventory: RespondPlots | RespondPlots2
    synced_plots: Sequence[Plot | Plot2]
    if version == "0.0.39":
        inventory = RespondPlots2.from_bytes(response.data)
        synced_plots = _convert_plot_info_list2(plot_infos)
        expected_response_type = ProtocolMessageTypes.respond_plots2
        expected_sync_type = ProtocolMessageTypes.plot_sync_loaded2
    else:
        inventory = RespondPlots.from_bytes(response.data)
        synced_plots = _convert_plot_info_list(plot_infos)
        expected_response_type = ProtocolMessageTypes.respond_plots
        expected_sync_type = ProtocolMessageTypes.plot_sync_loaded
    assert response.type == expected_response_type.value
    assert inventory.plots == synced_plots
    decoder = FarmerApiStub.metadata.message_type_to_request[expected_response_type].message_class
    assert decoder.from_bytes(response.data) == inventory

    sender = Sender(harvester.plot_manager, HarvestingMode.CPU)
    sender.set_connection(peer)
    sender.sync_start(2, True)
    sender.process_batch(plot_infos, 0)
    assert sender._messages[-1].message_type == expected_sync_type
    _, payload = sender._messages[-1].generate()

    connection = get_dummy_connection(NodeType.HARVESTER, bytes32.zeros)
    receiver = Receiver(connection, dummy_callback, DEFAULT_CONSTANTS)  # type: ignore[arg-type]
    _, start = sender._messages[0].generate()
    await receiver.sync_started(PlotSyncStart.from_bytes(bytes(start)))
    farmer_api = FarmerAPI(Mock(plot_sync_receivers={bytes32.zeros: receiver}))
    handler = FarmerAPI.metadata.message_type_to_request[expected_sync_type]
    await handler.method(farmer_api, bytes(payload), Mock(peer_node_id=bytes32.zeros))
    assert connection.last_sent_message is not None
    ack = PlotSyncResponse.from_bytes(connection.last_sent_message.data)
    assert ack.error is None
    assert ack.message_type == expected_sync_type.value
    for message_id, process in enumerate(
        [
            receiver.process_removed,
            receiver.process_invalid,
            receiver.process_keys_missing,
            receiver.process_duplicates,
        ],
        start=2,
    ):
        await process(PlotSyncPathList(plot_sync_identifier(sender._sync_id, uint64(message_id)), [], True))
    await receiver.sync_done(PlotSyncDone(plot_sync_identifier(sender._sync_id, uint64(6)), uint64(0)))

    expected_file_count = 2 if version == "0.0.39" else 1
    assert len(receiver.plots()) == expected_file_count
    assert receiver.to_dict(True)["plots"] == expected_file_count
    expected_plot_count = 1 + group_size if version == "0.0.39" else 1
    assert receiver.to_dict(True)["plot_count"] == expected_plot_count
    assert receiver.total_plot_size() == 100 * expected_file_count
    expected_effective_plot_size_v1: float = 0
    expected_effective_plot_size_v2: float = 0
    for plot in synced_plots:
        plot_size = float(_expected_plot_size(plot.param(), DEFAULT_CONSTANTS))
        if isinstance(plot, Plot2) and plot.is_v2():
            assert plot.group_size is not None
            expected_effective_plot_size_v2 += plot_size * plot.group_size
        else:
            expected_effective_plot_size_v1 += plot_size * UI_ACTUAL_SPACE_CONSTANT_FACTOR
    assert receiver.total_effective_plot_size() == int(
        expected_effective_plot_size_v1 + expected_effective_plot_size_v2
    )
    assert receiver.total_effective_plot_size_v1() == int(expected_effective_plot_size_v1)
    assert receiver.total_effective_plot_size_v2() == int(expected_effective_plot_size_v2)
    if version == "0.0.37":
        assert receiver.total_effective_plot_size_v2() == 0
    if version == "0.0.39":
        assert [plot.group_size for plot in receiver.to_dict()["plots"]] == [None, group_size]
    else:
        assert next(iter(receiver.plots().values())).compression_level == 0


class SyncStepData:
    state: State
    function: Any
    payload_type: Any
    args: Any

    def __init__(
        self, state: State, function: Callable[[_T_Streamable], Any], payload_type: type[_T_Streamable], *args: Any
    ) -> None:
        self.state = state
        self.function = function
        self.payload_type = payload_type
        self.args = args


def plot_sync_identifier(current_sync_id: uint64, message_id: uint64) -> PlotSyncIdentifier:
    return PlotSyncIdentifier(uint64(0), current_sync_id, message_id)


def create_payload(payload_type: Any, start: bool, *args: Any) -> Any:
    global next_message_id
    if start:
        next_message_id = uint64(0)
    next_identifier = plot_sync_identifier(uint64(1), next_message_id)
    next_message_id = uint64(next_message_id + 1)
    return payload_type(next_identifier, *args)


def assert_error_response(plot_sync: Receiver, error_code: ErrorCodes) -> None:
    connection = plot_sync.connection()
    assert connection is not None
    # WSChiaConnection doesn't have last_sent_message its part of the WSChiaConnectionDummy class used for testing
    message = connection.last_sent_message  # type: ignore[attr-defined]
    assert message is not None
    response: PlotSyncResponse = PlotSyncResponse.from_bytes(message.data)
    assert response.error is not None
    assert response.error.code == error_code.value


def pre_function_validate(receiver: Receiver, data: list[Plot2] | list[str], expected_state: State) -> None:
    if expected_state == State.loaded:
        for plot_info in data:
            assert type(plot_info) is Plot2
            assert plot_info.filename not in receiver.plots()
    elif expected_state == State.removed:
        for path in data:
            assert path in receiver.plots()
    elif expected_state == State.invalid:
        for path in data:
            assert path not in receiver.invalid()
    elif expected_state == State.keys_missing:
        for path in data:
            assert path not in receiver.keys_missing()
    elif expected_state == State.duplicates:
        for path in data:
            assert path not in receiver.duplicates()


def post_function_validate(receiver: Receiver, data: list[Plot2] | list[str], expected_state: State) -> None:
    if expected_state == State.loaded:
        for plot_info in data:
            assert type(plot_info) is Plot2
            assert plot_info.filename in receiver._current_sync.delta.valid.additions
    elif expected_state == State.removed:
        for path in data:
            assert path in receiver._current_sync.delta.valid.removals
    elif expected_state == State.invalid:
        for path in data:
            assert path in receiver._current_sync.delta.invalid.additions
    elif expected_state == State.keys_missing:
        for path in data:
            assert path in receiver._current_sync.delta.keys_missing.additions
    elif expected_state == State.duplicates:
        for path in data:
            assert path in receiver._current_sync.delta.duplicates.additions


@pytest.mark.anyio
async def run_sync_step(receiver: Receiver, sync_step: SyncStepData) -> None:
    assert receiver.current_sync().state == sync_step.state
    last_sync_time_before = receiver._last_sync.time_done
    # For the list types invoke the trigger function in batches
    if sync_step.payload_type in {PlotSyncPlotList2, PlotSyncPathList}:
        step_data, _ = sync_step.args
        assert len(step_data) == 10
        # Invoke batches of: 1, 2, 3, 4 items and validate the data against plot store before and after
        indexes = [0, 1, 3, 6, 10]
        for i in range(len(indexes) - 1):
            plots_processed_before = receiver.current_sync().plots_processed
            invoke_data = step_data[indexes[i] : indexes[i + 1]]
            pre_function_validate(receiver, invoke_data, sync_step.state)
            await sync_step.function(
                create_payload(sync_step.payload_type, False, invoke_data, i == (len(indexes) - 2))
            )
            post_function_validate(receiver, invoke_data, sync_step.state)
            if sync_step.state == State.removed:
                assert receiver.current_sync().plots_processed == plots_processed_before
            else:
                assert receiver.current_sync().plots_processed == plots_processed_before + len(invoke_data)
    else:
        # For Start/Done just invoke it..
        await sync_step.function(create_payload(sync_step.payload_type, sync_step.state == State.idle, *sync_step.args))
    # Make sure we moved to the next state
    assert receiver.current_sync().state != sync_step.state
    if sync_step.payload_type == PlotSyncDone:
        assert receiver._last_sync.time_done != last_sync_time_before
        assert receiver.last_sync().plots_processed == receiver.last_sync().plots_total
    else:
        assert receiver._last_sync.time_done == last_sync_time_before


def plot_sync_setup(seeded_random: random.Random) -> tuple[Receiver, list[SyncStepData]]:
    harvester_connection = get_dummy_connection(NodeType.HARVESTER, bytes32.random(seeded_random))
    receiver = Receiver(harvester_connection, dummy_callback, DEFAULT_CONSTANTS)  # type:ignore[arg-type]

    # Create example plot data
    path_list = [str(x) for x in range(40)]
    plot_info_list = [
        Plot2(
            filename=str(x),
            size=uint8(32) if int(x) % 2 == 0 else None,
            plot_id=bytes32.random(seeded_random) if int(x) % 2 == 0 else None,
            pool_contract_puzzle_hash=None,
            pool_public_key=None,
            plot_public_key=G1Element(),
            file_size=uint64(random.randint(0, 100)),
            time_modified=uint64(0),
            compression_level=uint8(0) if int(x) % 2 == 0 else None,
            group_plot_id=bytes32.random(seeded_random) if int(x) % 2 else None,
            strength=uint8(3) if int(x) % 2 else None,
            meta_group=uint8(0) if int(x) % 2 else None,
            group_size=uint16(8) if int(x) % 2 else None,
        )
        for x in path_list
    ]

    # Manually add the plots we want to remove in tests
    receiver._plots = {plot_info.filename: plot_info for plot_info in plot_info_list[0:10]}
    receiver._total_plot_size = sum(plot.file_size for plot in receiver.plots().values())
    receiver._total_effective_plot_size = int(
        sum(
            (1 if plot.is_v2() else UI_ACTUAL_SPACE_CONSTANT_FACTOR)
            * int(_expected_plot_size(plot.param(), DEFAULT_CONSTANTS))
            * plot.plot_count()
            for plot in receiver.plots().values()
        )
    )
    receiver._total_effective_plot_size_v1 = int(
        sum(
            UI_ACTUAL_SPACE_CONSTANT_FACTOR * int(_expected_plot_size(plot.param(), DEFAULT_CONSTANTS))
            for plot in receiver.plots().values()
            if not plot.is_v2()
        )
    )
    receiver._total_effective_plot_size_v2 = int(
        sum(
            int(_expected_plot_size(plot.param(), DEFAULT_CONSTANTS)) * plot.plot_count()
            for plot in receiver.plots().values()
            if plot.is_v2()
        )
    )
    sync_steps: list[SyncStepData] = [
        SyncStepData(
            State.idle,
            receiver.sync_started,
            PlotSyncStart,
            False,
            uint64(0),
            uint32(len(plot_info_list)),
            uint8(HarvestingMode.CPU),
        ),
        SyncStepData(State.loaded, receiver.process_loaded2, PlotSyncPlotList2, plot_info_list[10:20], True),
        SyncStepData(State.removed, receiver.process_removed, PlotSyncPathList, path_list[0:10], True),
        SyncStepData(State.invalid, receiver.process_invalid, PlotSyncPathList, path_list[20:30], True),
        SyncStepData(State.keys_missing, receiver.process_keys_missing, PlotSyncPathList, path_list[30:40], True),
        SyncStepData(State.duplicates, receiver.process_duplicates, PlotSyncPathList, path_list[10:20], True),
        SyncStepData(State.done, receiver.sync_done, PlotSyncDone, uint64(0)),
    ]

    return receiver, sync_steps


def test_default_values(seeded_random: random.Random) -> None:
    assert_default_values(
        Receiver(
            get_dummy_connection(
                NodeType.HARVESTER,
                bytes32.random(seeded_random),
            ),  # type:ignore[arg-type]
            dummy_callback,  # type:ignore[arg-type]
            DEFAULT_CONSTANTS,
        )
    )


@pytest.mark.anyio
async def test_reset(seeded_random: random.Random) -> None:
    receiver, _sync_steps = plot_sync_setup(seeded_random=seeded_random)
    connection_before = receiver.connection()
    # Assign some dummy values
    receiver._current_sync.state = State.done
    receiver._current_sync.sync_id = uint64(1)
    receiver._current_sync.next_message_id = uint64(1)
    receiver._current_sync.plots_processed = uint32(1)
    receiver._current_sync.plots_total = uint32(1)
    receiver._current_sync.delta.valid.additions = receiver.plots().copy()
    receiver._current_sync.delta.valid.removals = ["1"]
    receiver._current_sync.delta.invalid.additions = ["1"]
    receiver._current_sync.delta.invalid.removals = ["1"]
    receiver._current_sync.delta.keys_missing.additions = ["1"]
    receiver._current_sync.delta.keys_missing.removals = ["1"]
    receiver._current_sync.delta.duplicates.additions = ["1"]
    receiver._current_sync.delta.duplicates.removals = ["1"]
    receiver._current_sync.time_done = time.time()
    receiver._last_sync = dataclasses.replace(receiver._current_sync)
    receiver._invalid = ["1"]
    receiver._keys_missing = ["1"]
    receiver._duplicates = ["1"]

    receiver._last_sync.sync_id = uint64(1)
    # Call `reset` and make sure all expected values are set back to their defaults.
    receiver.reset()
    assert_default_values(receiver)
    assert receiver._current_sync.delta == Delta()
    # Connection should remain
    assert receiver.connection() == connection_before


def assert_plot_version_split(plot_sync_dict: dict[str, Any], plot_count_v1: int, plot_count_v2: int) -> None:
    assert plot_sync_dict["plot_count_v1"] == plot_count_v1
    assert plot_sync_dict["plot_count_v2"] == plot_count_v2
    assert plot_sync_dict["plot_count_v1"] + plot_sync_dict["plot_count_v2"] == plot_sync_dict["plot_count"]
    assert (
        plot_sync_dict["total_plot_size_v1"] + plot_sync_dict["total_plot_size_v2"] == plot_sync_dict["total_plot_size"]
    )


@pytest.mark.parametrize("counts_only", [True, False])
@pytest.mark.anyio
async def test_to_dict(counts_only: bool, seeded_random: random.Random) -> None:
    receiver, sync_steps = plot_sync_setup(seeded_random=seeded_random)
    plot_sync_dict_1 = receiver.to_dict(counts_only)

    assert get_list_or_len(plot_sync_dict_1["plots"], not counts_only) == 10
    assert get_list_or_len(plot_sync_dict_1["failed_to_open_filenames"], not counts_only) == 0
    assert get_list_or_len(plot_sync_dict_1["no_key_filenames"], not counts_only) == 0
    assert get_list_or_len(plot_sync_dict_1["duplicates"], not counts_only) == 0
    assert plot_sync_dict_1["total_plot_size"] == sum(plot.file_size for plot in receiver.plots().values())
    # 5 v1 plots and 5 v2 groups of 8 plots
    assert_plot_version_split(plot_sync_dict_1, plot_count_v1=5, plot_count_v2=40)
    assert plot_sync_dict_1["total_plot_size_v1"] == sum(
        plot.file_size for plot in receiver.plots().values() if not plot.is_v2()
    )
    assert plot_sync_dict_1["total_effective_plot_size"] == int(
        5 * UI_ACTUAL_SPACE_CONSTANT_FACTOR * _expected_plot_size(PlotParam.make_v1(32), DEFAULT_CONSTANTS)
        + 5 * 8 * _expected_plot_size(PlotParam.make_v2(0, 0, 3), DEFAULT_CONSTANTS)
    )
    assert plot_sync_dict_1["total_effective_plot_size_v1"] == int(
        5 * UI_ACTUAL_SPACE_CONSTANT_FACTOR * _expected_plot_size(PlotParam.make_v1(32), DEFAULT_CONSTANTS)
    )
    assert plot_sync_dict_1["total_effective_plot_size_v2"] == int(
        5 * 8 * _expected_plot_size(PlotParam.make_v2(0, 0, 3), DEFAULT_CONSTANTS)
    )
    assert plot_sync_dict_1["syncing"] is None
    assert plot_sync_dict_1["last_sync_time"] is None
    assert plot_sync_dict_1["connection"] == {
        "node_id": receiver.connection().peer_node_id,
        "host": receiver.connection().peer_info.host,
        "port": receiver.connection().peer_info.port,
    }
    assert plot_sync_dict_1["harvesting_mode"] is None

    # We should get equal dicts
    assert plot_sync_dict_1 == receiver.to_dict(counts_only)
    # But unequal dicts wit the opposite counts_only value
    assert plot_sync_dict_1 != receiver.to_dict(not counts_only)

    expected_plot_files_processed: int = 0
    expected_plot_files_total: int = sync_steps[State.idle].args[2]

    # Walk through all states from idle to done and run them with the test data and validate the sync progress
    for state in State:
        await run_sync_step(receiver, sync_steps[state])

        if state not in {State.idle, State.removed, State.done}:
            expected_plot_files_processed += len(sync_steps[state].args[0])

        sync_data = receiver.to_dict()["syncing"]
        if state == State.done:
            expected_sync_data = None
        else:
            expected_sync_data = {
                "initial": True,
                "plot_files_processed": expected_plot_files_processed,
                "plot_files_total": expected_plot_files_total,
            }
        assert sync_data == expected_sync_data

    plot_sync_dict_3 = receiver.to_dict(counts_only)
    loaded_plots = sync_steps[State.loaded].args[0]
    assert get_list_or_len(loaded_plots, counts_only) == plot_sync_dict_3["plots"]
    assert (
        get_list_or_len(sync_steps[State.invalid].args[0], counts_only) == plot_sync_dict_3["failed_to_open_filenames"]
    )
    assert get_list_or_len(sync_steps[State.keys_missing].args[0], counts_only) == plot_sync_dict_3["no_key_filenames"]
    assert get_list_or_len(sync_steps[State.duplicates].args[0], counts_only) == plot_sync_dict_3["duplicates"]

    assert plot_sync_dict_3["total_plot_size"] == sum(plot.file_size for plot in receiver.plots().values())
    assert_plot_version_split(plot_sync_dict_3, plot_count_v1=5, plot_count_v2=40)
    # the sync test paths have no plot file extension, so they count as v1
    assert plot_sync_dict_3["failed_to_open_filenames_v1"] == plot_sync_dict_3["failed_to_open_filenames"]
    assert plot_sync_dict_3["failed_to_open_filenames_v2"] == get_list_or_len([], counts_only)
    assert plot_sync_dict_3["total_effective_plot_size"] == int(
        5 * UI_ACTUAL_SPACE_CONSTANT_FACTOR * _expected_plot_size(PlotParam.make_v1(32), DEFAULT_CONSTANTS)
        + 5 * 8 * _expected_plot_size(PlotParam.make_v2(0, 0, 3), DEFAULT_CONSTANTS)
    )
    assert plot_sync_dict_3["total_effective_plot_size_v1"] == int(
        5 * UI_ACTUAL_SPACE_CONSTANT_FACTOR * _expected_plot_size(PlotParam.make_v1(32), DEFAULT_CONSTANTS)
    )
    assert plot_sync_dict_3["total_effective_plot_size_v2"] == int(
        5 * 8 * _expected_plot_size(PlotParam.make_v2(0, 0, 3), DEFAULT_CONSTANTS)
    )
    assert plot_sync_dict_3["last_sync_time"] > 0
    assert plot_sync_dict_3["syncing"] is None
    assert sync_steps[State.idle].args[3] == plot_sync_dict_3["harvesting_mode"]

    # Trigger a repeated plot sync
    await receiver.sync_started(
        PlotSyncStart(
            PlotSyncIdentifier(uint64(time.time()), uint64(receiver.last_sync().sync_id + 1), uint64(0)),
            False,
            receiver.last_sync().sync_id,
            uint32(1),
            uint8(HarvestingMode.CPU),
        )
    )
    assert receiver.to_dict()["syncing"] == {
        "initial": False,
        "plot_files_processed": 0,
        "plot_files_total": 1,
    }


@pytest.mark.parametrize("counts_only", [True, False])
def test_to_dict_splits_unusable_plot_files_by_extension(counts_only: bool, seeded_random: random.Random) -> None:
    receiver, _ = plot_sync_setup(seeded_random=seeded_random)
    receiver._invalid = ["/plots/a.plot", "/plots/b.gplot", "/plots/c.gplot"]
    receiver._keys_missing = ["/plots/d.gplot"]
    receiver._duplicates = ["/plots/e.plot", "/plots/f.plot"]

    plot_sync_dict = receiver.to_dict(counts_only)

    # the v1 and v2 parts are lists or counts, like the field they split
    assert plot_sync_dict["failed_to_open_filenames_v1"] == get_list_or_len(["/plots/a.plot"], counts_only)
    assert plot_sync_dict["failed_to_open_filenames_v2"] == get_list_or_len(
        ["/plots/b.gplot", "/plots/c.gplot"], counts_only
    )
    assert plot_sync_dict["no_key_filenames_v1"] == get_list_or_len([], counts_only)
    assert plot_sync_dict["no_key_filenames_v2"] == get_list_or_len(["/plots/d.gplot"], counts_only)
    assert plot_sync_dict["duplicates_v1"] == get_list_or_len(["/plots/e.plot", "/plots/f.plot"], counts_only)
    assert plot_sync_dict["duplicates_v2"] == get_list_or_len([], counts_only)
    assert plot_sync_dict["failed_to_open_filenames"] == get_list_or_len(receiver._invalid, counts_only)


@pytest.mark.anyio
async def test_sync_flow(seeded_random: random.Random) -> None:
    receiver, sync_steps = plot_sync_setup(seeded_random=seeded_random)

    for plot_info in sync_steps[State.loaded].args[0]:
        assert plot_info.filename not in receiver.plots()

    for path in sync_steps[State.removed].args[0]:
        assert path in receiver.plots()

    for path in sync_steps[State.invalid].args[0]:
        assert path not in receiver.invalid()

    for path in sync_steps[State.keys_missing].args[0]:
        assert path not in receiver.keys_missing()

    for path in sync_steps[State.duplicates].args[0]:
        assert path not in receiver.duplicates()

    # Walk through all states from idle to done and run them with the test data
    for state in State:
        await run_sync_step(receiver, sync_steps[state])

    for plot_info in sync_steps[State.loaded].args[0]:
        assert plot_info.filename in receiver.plots()

    for path in sync_steps[State.removed].args[0]:
        assert path not in receiver.plots()

    for path in sync_steps[State.invalid].args[0]:
        assert path in receiver.invalid()

    for path in sync_steps[State.keys_missing].args[0]:
        assert path in receiver.keys_missing()

    for path in sync_steps[State.duplicates].args[0]:
        assert path in receiver.duplicates()

    # We should be in idle state again
    assert receiver.current_sync().state == State.idle


@pytest.mark.anyio
async def test_invalid_ids(seeded_random: random.Random) -> None:
    receiver, sync_steps = plot_sync_setup(seeded_random=seeded_random)
    for state in State:
        assert receiver.current_sync().state == state
        current_step = sync_steps[state]
        if receiver.current_sync().state == State.idle:
            # Set last_sync_id for the tests below
            receiver._last_sync.sync_id = uint64(1)
            # Test "sync_started last doesn't match"
            invalid_last_sync_id_param = PlotSyncStart(
                plot_sync_identifier(uint64(0), uint64(0)), False, uint64(2), uint32(0), uint8(HarvestingMode.CPU)
            )
            await current_step.function(invalid_last_sync_id_param)
            assert_error_response(receiver, ErrorCodes.invalid_last_sync_id)
            # Test "last_sync_id == new_sync_id"
            invalid_sync_id_match_param = PlotSyncStart(
                plot_sync_identifier(uint64(1), uint64(0)), False, uint64(1), uint32(0), uint8(HarvestingMode.CPU)
            )
            await current_step.function(invalid_sync_id_match_param)
            assert_error_response(receiver, ErrorCodes.sync_ids_match)
            # Reset the last_sync_id to the default
            receiver._last_sync.sync_id = uint64(0)
        else:
            # Test invalid sync_id
            invalid_sync_id_param = current_step.payload_type(
                plot_sync_identifier(uint64(10), uint64(receiver.current_sync().next_message_id)), *current_step.args
            )
            await current_step.function(invalid_sync_id_param)
            assert_error_response(receiver, ErrorCodes.invalid_identifier)
            # Test invalid message_id
            invalid_message_id_param = current_step.payload_type(
                plot_sync_identifier(
                    receiver.current_sync().sync_id, uint64(receiver.current_sync().next_message_id + 1)
                ),
                *current_step.args,
            )
            await current_step.function(invalid_message_id_param)
            assert_error_response(receiver, ErrorCodes.invalid_identifier)
        payload = create_payload(current_step.payload_type, state == State.idle, *current_step.args)
        await current_step.function(payload)


@pytest.mark.parametrize(
    ["state_to_fail", "expected_error_code"],
    [
        pytest.param(State.loaded, ErrorCodes.plot_already_available, id="already available plots"),
        pytest.param(State.invalid, ErrorCodes.plot_already_available, id="already available paths"),
        pytest.param(State.removed, ErrorCodes.plot_not_available, id="not available"),
    ],
)
@pytest.mark.anyio
async def test_plot_errors(state_to_fail: State, expected_error_code: ErrorCodes, seeded_random: random.Random) -> None:
    receiver, sync_steps = plot_sync_setup(seeded_random=seeded_random)
    for state in State:
        assert receiver.current_sync().state == state
        current_step = sync_steps[state]
        if state == state_to_fail:
            plot_infos, _ = current_step.args
            await current_step.function(create_payload(current_step.payload_type, False, plot_infos, False))
            identifier = plot_sync_identifier(receiver.current_sync().sync_id, receiver.current_sync().next_message_id)
            invalid_payload = current_step.payload_type(identifier, plot_infos, True)
            await current_step.function(invalid_payload)
            if state == state_to_fail:
                assert_error_response(receiver, expected_error_code)
                return
        else:
            await current_step.function(
                create_payload(current_step.payload_type, state == State.idle, *current_step.args)
            )
    assert False, "Didn't fail in the expected state"
