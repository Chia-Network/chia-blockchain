from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from chia.data_layer.data_layer_server import DataLayerServer
from chia.server.signal_handlers import SignalHandlers
from chia.server.upnp import UPnP

pytestmark = pytest.mark.data_layer


class RecordingUPnP(UPnP):
    """Records what the server asks of UPnP without touching the network."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, ...]] = []

    def setup(self) -> None:
        self.calls.append(("setup",))

    def remap(self, port: int) -> None:
        self.calls.append(("remap", str(port)))

    def release(self, port: int) -> None:
        self.calls.append(("release", str(port)))

    def shutdown(self) -> None:
        self.calls.append(("shutdown",))


async def run_server(root_path: Path, config: dict[str, Any]) -> RecordingUPnP:
    upnp = RecordingUPnP()
    server = DataLayerServer(
        root_path=root_path,
        config=config,
        log=logging.getLogger(__name__),
        shutdown_event=asyncio.Event(),
        upnp=upnp,
    )
    await server.start(signal_handlers=MagicMock(spec=SignalHandlers))
    server.close()
    await server.await_closed()
    return upnp


def make_config(root_path: Path, **extra: Any) -> dict[str, Any]:
    return {
        "host_ip": "127.0.0.1",
        "host_port": 0,
        "selected_network": "testnet",
        "server_files_location": str(root_path / "server_files_CHALLENGE"),
        **extra,
    }


@pytest.mark.anyio
async def test_upnp_disabled_by_config(tmp_path: Path) -> None:
    upnp = await run_server(tmp_path, make_config(tmp_path, enable_upnp=False))

    assert ("setup",) not in upnp.calls
    assert not any(call[0] == "remap" for call in upnp.calls)


@pytest.mark.parametrize(
    argnames="extra",
    argvalues=[{"enable_upnp": True}, {}],
    ids=["enabled", "key missing from an older config"],
)
@pytest.mark.anyio
async def test_upnp_enabled_by_config_or_by_default(tmp_path: Path, extra: dict[str, Any]) -> None:
    upnp = await run_server(tmp_path, make_config(tmp_path, **extra))

    assert upnp.calls[:2] == [("setup",), ("remap", "0")]
