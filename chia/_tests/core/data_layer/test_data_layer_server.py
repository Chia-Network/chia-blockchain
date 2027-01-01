from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest

from chia.data_layer.data_layer_server import DataLayerServer
from chia.server.signal_handlers import SignalHandlers
from chia.server.upnp import UPnP
from chia.util.network import WebServer

pytestmark = pytest.mark.data_layer


@pytest.mark.anyio
@pytest.mark.parametrize(
    "extra,enabled",
    [
        ({"enable_upnp": False}, False),
        ({"enable_upnp": True}, True),
        ({}, True),
    ],
)
async def test_upnp(tmp_path: Path, extra: dict[str, bool], enabled: bool) -> None:
    config = {"host_ip": "127.0.0.1", "host_port": 18575, "selected_network": "testnet", **extra}
    upnp = MagicMock(spec=UPnP)
    server = DataLayerServer(tmp_path, config, logging.getLogger(__name__), asyncio.Event(), upnp=upnp)

    with patch.object(WebServer, "create") as create:
        await server.start(signal_handlers=MagicMock(spec=SignalHandlers))

    create.assert_awaited_once()
    assert upnp.method_calls == ([call.setup(), call.remap(18575)] if enabled else [])
