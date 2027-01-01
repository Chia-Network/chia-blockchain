from __future__ import annotations

import asyncio
import enum
import logging
import re
import sys
import time
import types
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from chia_rs import CoinState, FullBlock, G1Element, G2Element, HeaderBlock, PrivateKey
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint8, uint32, uint64, uint128
from packaging.version import Version

from chia._tests.conftest import ConsensusMode
from chia._tests.connection_utils import add_dummy_connection_wsc
from chia._tests.environments.wallet import WalletTestFramework
from chia._tests.util.db_connection import DBConnection
from chia._tests.util.misc import CoinGenerator, patch_request_handler
from chia._tests.util.setup_nodes import OldSimulatorsAndWallets
from chia._tests.util.time_out_assert import time_out_assert
from chia.consensus.blockchain import AddBlockResult
from chia.consensus.generator_tools import get_block_header
from chia.daemon.server import WebSocketServer, daemon_launch_lock_path
from chia.full_node.full_node_api import FullNodeAPI
from chia.protocols import wallet_protocol
from chia.protocols.fee_estimate import FeeEstimateGroup
from chia.protocols.outbound_message import Message, NodeType, make_msg
from chia.protocols.protocol_message_types import ProtocolMessageTypes
from chia.server.api_protocol import Self
from chia.server.server import ChiaServer
from chia.server.ws_connection import WSChiaConnection
from chia.simulator.add_blocks_in_batches import add_blocks_in_batches
from chia.simulator.block_tools import test_constants
from chia.simulator.simulator_protocol import FarmNewBlockProtocol
from chia.simulator.socket import find_available_listen_port
from chia.ssl.create_ssl import create_all_ssl
from chia.types.blockchain_format.coin import Coin
from chia.types.mempool_inclusion_status import MempoolInclusionStatus
from chia.types.peer_info import PeerInfo
from chia.util.bech32m import encode_puzzle_hash
from chia.util.config import load_config, lock_and_load_config, save_config
from chia.util.errors import Err
from chia.util.hash import std_hash
from chia.util.keychain import Keychain, KeyData, generate_mnemonic
from chia.util.lock import Lockfile
from chia.wallet.conditions import ConditionValidTimes
from chia.wallet.transaction_record import TransactionRecord
from chia.wallet.util.peer_request_cache import PeerRequestCache
from chia.wallet.util.transaction_type import TransactionType
from chia.wallet.util.tx_config import DEFAULT_TX_CONFIG
from chia.wallet.util.wallet_sync_utils import PeerRequestException
from chia.wallet.wallet_node import Balance, WalletNode, request_and_validate_header_block
from chia.wallet.wallet_node_api import WalletNodeAPI
from chia.wallet.wallet_spend_bundle import WalletSpendBundle
from chia.wallet.wallet_transaction_store import WalletTransactionStore


def _attach_mock_server(node: WalletNode) -> None:
    """Attach a minimal server so `_start_with_fingerprint` can call `initialize_wallet_peers`."""
    mock_server = MagicMock()
    mock_server.close_all_connections = AsyncMock()
    node.set_server(cast(ChiaServer, mock_server))


@pytest.fixture(scope="function", params=[True, False], ids=["local_keychain", "daemon_keychain"])
async def wallet_node_and_keychain(
    root_path_populated_with_config: Path,
    get_temp_keyring: Keychain,
    request: pytest.FixtureRequest,
) -> AsyncIterator[tuple[WalletNode, Keychain]]:
    """
    Parametrize WalletNode key access via a local keychain vs connecting to the daemon keychain.
    When request.param is True, a local keychain is passed to WalletNode.
    When False, no keychain is passed and WalletNode connects to the daemon for keychain access.
    """
    root_path = root_path_populated_with_config
    config = load_config(root_path, "config.yaml", "wallet")
    # Avoid starting WalletPeers during `_start_with_fingerprint` against the mock server.
    config["testing"] = True

    async def cleanup_node(node: WalletNode) -> None:
        node._close()
        if node._keychain_proxy is not None:
            await node._keychain_proxy.close()
            node._keychain_proxy = None
        await node._await_closed()

    if request.param:
        node = WalletNode(config, root_path, test_constants, get_temp_keyring)
        _attach_mock_server(node)
        try:
            yield node, get_temp_keyring
        finally:
            await cleanup_node(node)
        return

    create_all_ssl(root_path)
    with lock_and_load_config(root_path, "config.yaml") as full_config:
        full_config["daemon_port"] = find_available_listen_port(name="daemon")
        save_config(root_path, "config.yaml", full_config)
    crt_path = root_path / full_config["daemon_ssl"]["private_crt"]
    key_path = root_path / full_config["daemon_ssl"]["private_key"]
    ca_crt_path = root_path / full_config["private_ssl_ca"]["crt"]
    ca_key_path = root_path / full_config["private_ssl_ca"]["key"]
    with Lockfile.create(daemon_launch_lock_path(root_path)):
        ws_server = WebSocketServer(root_path, ca_crt_path, ca_key_path, crt_path, key_path)
        async with ws_server.run():
            keychain = ws_server.keychain_server._default_keychain
            node = WalletNode(config, root_path, test_constants)
            _attach_mock_server(node)
            try:
                yield node, keychain
            finally:
                await cleanup_node(node)


@pytest.mark.anyio
async def test_get_private_key(wallet_node_and_keychain: tuple[WalletNode, Keychain]) -> None:
    node, keychain = wallet_node_and_keychain
    sk = keychain.add_key(generate_mnemonic())
    fingerprint = sk.get_g1().get_fingerprint()

    key = await node.get_key(fingerprint)

    assert key is not None
    assert key.secret_key is not None
    assert key.fingerprint == fingerprint


@pytest.mark.anyio
async def test_get_private_key_default_key(wallet_node_and_keychain: tuple[WalletNode, Keychain]) -> None:
    node, keychain = wallet_node_and_keychain
    sk = keychain.add_key(generate_mnemonic())
    fingerprint = sk.get_g1().get_fingerprint()

    # Add a couple more keys
    keychain.add_key(generate_mnemonic())
    keychain.add_key(generate_mnemonic())

    # When no fingerprint is provided, we should get the default (first) key
    key = await node.get_key(None)

    assert key is not None
    assert key.secret_key is not None
    assert key.fingerprint == fingerprint


@pytest.mark.anyio
@pytest.mark.parametrize("fingerprint", [None, 1234567890])
async def test_get_private_key_missing_key(
    wallet_node_and_keychain: tuple[WalletNode, Keychain], fingerprint: int | None
) -> None:
    node, _keychain = wallet_node_and_keychain  # empty keyring

    # Keyring is empty, so requesting a key by fingerprint or None should return None
    key = await node.get_key(fingerprint)

    assert key is None


@pytest.mark.anyio
async def test_get_private_key_missing_key_use_default(wallet_node_and_keychain: tuple[WalletNode, Keychain]) -> None:
    node, keychain = wallet_node_and_keychain
    sk = keychain.add_key(generate_mnemonic())
    fingerprint = sk.get_g1().get_fingerprint()

    # Stupid sanity check that the fingerprint we're going to use isn't actually in the keychain
    assert fingerprint != 1234567890

    # When fingerprint is provided and the key is missing, we should get the default (first) key
    key = await node.get_key(1234567890)

    assert key is not None
    assert key.secret_key is not None
    assert key.fingerprint == fingerprint


@pytest.mark.anyio
async def test_get_public_key(wallet_node_and_keychain: tuple[WalletNode, Keychain]) -> None:
    node, keychain = wallet_node_and_keychain
    pk: G1Element = keychain.add_key(
        "c00000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000",
        None,
        private=False,
    )
    fingerprint: int = pk.get_fingerprint()

    key = await node.get_key(fingerprint, private=False)

    assert key is not None
    assert key.secret_key is None
    assert key.fingerprint == fingerprint


@pytest.mark.anyio
async def test_get_public_key_default_key(wallet_node_and_keychain: tuple[WalletNode, Keychain]) -> None:
    node, keychain = wallet_node_and_keychain
    pk: G1Element = keychain.add_key(
        "c00000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000",
        None,
        private=False,
    )
    fingerprint: int = pk.get_fingerprint()

    # Add a couple more keys
    keychain.add_key(
        "83062a1b26d27820600eac4e31c1a890a6ba026b28bb96bb66454e9ce1033f4cba8824259dc17dc3b643ab1003e6b961",
        None,
        private=False,
    )
    keychain.add_key(
        "a272d5aaa6046e64bd7fd69bae288b9f9e5622c13058ec7d1b85e3d4d1acfa5d63d6542336c7b24d2fceab991919e989",
        None,
        private=False,
    )

    # When no fingerprint is provided, we should get the default (first) key
    key = await node.get_key(None, private=False)

    assert key is not None
    assert key.secret_key is None
    assert key.fingerprint == fingerprint


@pytest.mark.anyio
@pytest.mark.parametrize("fingerprint", [None, 1234567890])
async def test_get_public_key_missing_key(
    wallet_node_and_keychain: tuple[WalletNode, Keychain], fingerprint: int | None
) -> None:
    node, _keychain = wallet_node_and_keychain  # empty keyring

    # Keyring is empty, so requesting a key by fingerprint or None should return None
    key = await node.get_key(fingerprint, private=False)

    assert key is None


@pytest.mark.anyio
async def test_get_public_key_missing_key_use_default(wallet_node_and_keychain: tuple[WalletNode, Keychain]) -> None:
    node, keychain = wallet_node_and_keychain
    pk: G1Element = keychain.add_key(
        "c00000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000",
        None,
        private=False,
    )
    fingerprint: int = pk.get_fingerprint()

    # Stupid sanity check that the fingerprint we're going to use isn't actually in the keychain
    assert fingerprint != 1234567890

    # When fingerprint is provided and the key is missing, we should get the default (first) key
    key = await node.get_key(1234567890, private=False)

    assert key is not None
    assert key.secret_key is None
    assert key.fingerprint == fingerprint


@pytest.mark.anyio
async def test_start_with_fingerprint_no_keys(wallet_node_and_keychain: tuple[WalletNode, Keychain]) -> None:
    node, _keychain = wallet_node_and_keychain  # empty keyring

    assert await node._start_with_fingerprint() is False
    assert node.logged_in is False


@pytest.mark.anyio
async def test_start_with_fingerprint_public_only_key(
    wallet_node_and_keychain: tuple[WalletNode, Keychain],
) -> None:
    """
    Starting with a public-only key must succeed for both local and daemon keychains.
    This exercises the `or_public` fallback: private lookup finds the key but has no secrets.
    """
    node, keychain = wallet_node_and_keychain
    pk: G1Element = keychain.add_key(
        "c00000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000",
        None,
        private=False,
    )
    fingerprint = pk.get_fingerprint()

    assert await node._start_with_fingerprint(fingerprint=fingerprint) is True
    assert node.logged_in_fingerprint == fingerprint
    assert node.wallet_state_manager.private_key is None
    assert node.wallet_state_manager.root_pubkey == pk


def test_log_in(root_path_populated_with_config: Path, get_temp_keyring: Keychain) -> None:
    root_path = root_path_populated_with_config
    keychain = get_temp_keyring
    config = load_config(root_path, "config.yaml", "wallet")
    node = WalletNode(config, root_path, test_constants)
    sk = keychain.add_key(generate_mnemonic())
    fingerprint = sk.get_g1().get_fingerprint()

    node.log_in(fingerprint)

    assert node.logged_in is True
    assert node.logged_in_fingerprint == fingerprint
    assert node.get_last_used_fingerprint() == fingerprint


def test_log_in_failure_to_write_last_used_fingerprint(
    root_path_populated_with_config: Path, get_temp_keyring: Keychain, monkeypatch: pytest.MonkeyPatch
) -> None:
    called_update_last_used_fingerprint: bool = False

    def patched_update_last_used_fingerprint(self: Self) -> None:
        nonlocal called_update_last_used_fingerprint
        called_update_last_used_fingerprint = True
        raise Exception("Generic write failure")

    with monkeypatch.context() as m:
        m.setattr(WalletNode, "update_last_used_fingerprint", patched_update_last_used_fingerprint)
        root_path = root_path_populated_with_config
        keychain = get_temp_keyring
        config = load_config(root_path, "config.yaml", "wallet")
        node = WalletNode(config, root_path, test_constants)
        sk = keychain.add_key(generate_mnemonic())
        fingerprint = sk.get_g1().get_fingerprint()

        # Expect log_in to succeed, even though we can't write the last used fingerprint
        node.log_in(fingerprint)

        assert node.logged_in is True
        assert node.logged_in_fingerprint == fingerprint
        assert node.get_last_used_fingerprint() is None
        assert called_update_last_used_fingerprint is True


def test_log_out(root_path_populated_with_config: Path, get_temp_keyring: Keychain) -> None:
    root_path = root_path_populated_with_config
    keychain = get_temp_keyring
    config = load_config(root_path, "config.yaml", "wallet")
    node = WalletNode(config, root_path, test_constants)
    sk = keychain.add_key(generate_mnemonic())
    fingerprint = sk.get_g1().get_fingerprint()

    node.log_in(fingerprint)

    assert node.logged_in is True
    assert node.logged_in_fingerprint == fingerprint
    assert node.get_last_used_fingerprint() == fingerprint

    node.log_out()

    assert node.logged_in is False
    assert node.logged_in_fingerprint is None
    assert node.get_last_used_fingerprint() == fingerprint


def test_get_last_used_fingerprint_path(root_path_populated_with_config: Path) -> None:
    root_path = root_path_populated_with_config
    config = load_config(root_path, "config.yaml", "wallet")
    node = WalletNode(config, root_path, test_constants)
    path = node.get_last_used_fingerprint_path()

    assert path == root_path / "wallet" / "db" / "last_used_fingerprint"


def test_get_last_used_fingerprint(root_path_populated_with_config: Path) -> None:
    path = root_path_populated_with_config / "wallet" / "db" / "last_used_fingerprint"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("1234567890")

    root_path = root_path_populated_with_config
    config = load_config(root_path, "config.yaml", "wallet")
    node = WalletNode(config, root_path, test_constants)
    last_used_fingerprint = node.get_last_used_fingerprint()

    assert last_used_fingerprint == 1234567890


def test_get_last_used_fingerprint_file_doesnt_exist(root_path_populated_with_config: Path) -> None:
    root_path = root_path_populated_with_config
    config = load_config(root_path, "config.yaml", "wallet")
    node = WalletNode(config, root_path, test_constants)
    last_used_fingerprint = node.get_last_used_fingerprint()

    assert last_used_fingerprint is None


def test_get_last_used_fingerprint_file_cant_read_unix(root_path_populated_with_config: Path) -> None:
    if sys.platform in {"win32", "cygwin"}:
        pytest.skip("Setting UNIX file permissions doesn't apply to Windows")

    root_path = root_path_populated_with_config
    config = load_config(root_path, "config.yaml", "wallet")
    node = WalletNode(config, root_path, test_constants)
    path = node.get_last_used_fingerprint_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("1234567890")

    assert node.get_last_used_fingerprint() == 1234567890

    # Make the file unreadable
    path.chmod(0o000)

    last_used_fingerprint = node.get_last_used_fingerprint()

    assert last_used_fingerprint is None

    # Verify that the file is unreadable
    with pytest.raises(PermissionError):
        path.read_text()

    # Calling get_last_used_fingerprint() should not throw an exception
    assert node.get_last_used_fingerprint() is None

    path.chmod(0o600)


def test_get_last_used_fingerprint_file_cant_read_win32(
    root_path_populated_with_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform not in {"win32", "cygwin"}:
        pytest.skip("Windows-specific test")

    called_read_text = False

    def patched_pathlib_path_read_text(self: Self) -> str:
        nonlocal called_read_text
        called_read_text = True
        raise PermissionError("Permission denied")

    root_path = root_path_populated_with_config
    config = load_config(root_path, "config.yaml", "wallet")
    node = WalletNode(config, root_path, test_constants)
    path = node.get_last_used_fingerprint_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("1234567890")

    assert node.get_last_used_fingerprint() == 1234567890

    # Make the file unreadable. Doing this with pywin32 is more trouble than it's worth. All we care about is that
    # get_last_used_fingerprint doesn't throw an exception.
    with monkeypatch.context() as m:
        from pathlib import WindowsPath

        m.setattr(WindowsPath, "read_text", patched_pathlib_path_read_text)

        # Calling get_last_used_fingerprint() should not throw an exception
        last_used_fingerprint: int | None = node.get_last_used_fingerprint()

        # Verify that the file is unreadable
        assert called_read_text is True
        assert last_used_fingerprint is None


def test_get_last_used_fingerprint_file_with_whitespace(root_path_populated_with_config: Path) -> None:
    root_path = root_path_populated_with_config
    config = load_config(root_path, "config.yaml", "wallet")
    node = WalletNode(config, root_path, test_constants)
    path = node.get_last_used_fingerprint_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n\r\n \t1234567890\r\n\n")

    assert node.get_last_used_fingerprint() == 1234567890


def test_update_last_used_fingerprint_missing_fingerprint(root_path_populated_with_config: Path) -> None:
    root_path = root_path_populated_with_config
    config = load_config(root_path, "config.yaml", "wallet")
    node = WalletNode(config, root_path, test_constants)
    node.logged_in_fingerprint = None

    with pytest.raises(AssertionError):
        node.update_last_used_fingerprint()


def test_update_last_used_fingerprint_create_intermediate_dirs(root_path_populated_with_config: Path) -> None:
    root_path = root_path_populated_with_config
    config = load_config(root_path, "config.yaml", "wallet")
    node = WalletNode(config, root_path, test_constants)
    node.logged_in_fingerprint = 9876543210
    path = node.get_last_used_fingerprint_path()

    assert path.parent.exists() is False

    node.update_last_used_fingerprint()

    assert path.parent.exists() is True


def test_update_last_used_fingerprint(root_path_populated_with_config: Path) -> None:
    root_path = root_path_populated_with_config
    config = load_config(root_path, "config.yaml", "wallet")
    node = WalletNode(config, root_path, test_constants)
    node.logged_in_fingerprint = 9876543210
    path = node.get_last_used_fingerprint_path()

    node.update_last_used_fingerprint()

    assert path.exists() is True
    assert path.read_text() == "9876543210"


@pytest.mark.parametrize("testing", [True, False])
@pytest.mark.parametrize("offset", [0, 550, 650])
def test_timestamp_in_sync(root_path_populated_with_config: Path, testing: bool, offset: int) -> None:
    root_path = root_path_populated_with_config
    config = load_config(root_path, "config.yaml", "wallet")
    wallet_node = WalletNode(config, root_path, test_constants)
    now = time.time()
    wallet_node.config["testing"] = testing

    expected = testing or offset < 600
    assert wallet_node.is_timestamp_in_sync(uint64(now - offset)) == expected


@pytest.mark.anyio
@pytest.mark.standard_block_tools
async def test_get_timestamp_for_height_from_peer(
    simulator_and_wallet: OldSimulatorsAndWallets, self_hostname: str, caplog: pytest.LogCaptureFixture
) -> None:
    [full_node_api], [(wallet_node, wallet_server)], _ = simulator_and_wallet

    async def get_timestamp(height: int) -> uint64 | None:
        return await wallet_node.get_timestamp_for_height_from_peer(uint32(height), full_node_peer)

    await wallet_server.start_client(PeerInfo(self_hostname, full_node_api.server.get_port()), None)
    wallet = wallet_node.wallet_state_manager.main_wallet
    await full_node_api.farm_blocks_to_wallet(2, wallet)
    full_node_peer = next(iter(wallet_server.all_connections.values()))
    # There should be no timestamp available for height 10
    assert await get_timestamp(10) is None
    # The timestamp at peak height should match the one from the full node block_store.
    peak = await wallet_node.wallet_state_manager.blockchain.get_peak_block()
    assert peak is not None
    timestamp_at_peak = await get_timestamp(peak.height)
    block_at_peak = (await full_node_api.full_node.block_store.get_full_blocks_at([peak.height]))[0]
    assert block_at_peak.foliage_transaction_block is not None
    assert timestamp_at_peak == block_at_peak.foliage_transaction_block.timestamp
    # Clear the cache and add the peak back with a modified timestamp
    cache = wallet_node.get_cache_for_peer(full_node_peer)
    cache.clear_after_height(0)
    modified_foliage_transaction_block = block_at_peak.foliage_transaction_block.replace(
        timestamp=uint64(timestamp_at_peak + 1)
    )
    modified_peak = peak.replace(foliage_transaction_block=modified_foliage_transaction_block)
    cache.add_to_blocks(modified_peak)
    # Now the call should make use of the cached, modified block
    assert await get_timestamp(peak.height) == timestamp_at_peak + 1
    # After the clearing the cache it should fetch the actual timestamp again
    cache.clear_after_height(0)
    assert await get_timestamp(peak.height) == timestamp_at_peak
    # Test block cache usage
    # Start at a non transaction block to exercise backtracking to the previous
    # transaction block, where the timestamp is cached.
    height = next(
        (
            h
            for h in range(1, peak.height)
            if not full_node_api.full_node.blockchain.height_to_block_record(uint32(h)).is_transaction_block
        ),
        None,
    )
    assert height is not None
    cache.clear_after_height(0)
    with caplog.at_level(logging.DEBUG):
        await get_timestamp(height)
    block = cache.get_block(uint32(height))
    assert block is not None
    assert f"get_timestamp_for_height_from_peer cache miss for height {height}" in caplog.text
    assert f"get_timestamp_for_height_from_peer add to cache for height {height}" in caplog.text
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        await get_timestamp(height)
    assert f"get_timestamp_for_height_from_peer use cached block for height {height - 1}" not in caplog.text
    assert f"get_timestamp_for_height_from_peer use cached block for height {height}" in caplog.text


@pytest.mark.anyio
async def test_get_timestamp_for_height_from_peer_backtracks_to_tx_block_deterministic(
    root_path_populated_with_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import chia.wallet.wallet_node as wallet_node_module

    config = load_config(root_path_populated_with_config, "config.yaml", "wallet")
    wallet_node = WalletNode(config, root_path_populated_with_config, test_constants)
    peer = MagicMock()
    peer.peer_node_id = bytes32(b"\xab" * 32)
    requested_ranges: list[tuple[int, int]] = []

    def make_header_block(height: int, *, is_transaction_block: bool, timestamp: int | None = None) -> Any:
        block = MagicMock()
        block.height = uint32(height)
        block.is_transaction_block = is_transaction_block
        if is_transaction_block:
            foliage_tx = MagicMock()
            foliage_tx.timestamp = uint64(timestamp if timestamp is not None else 0)
            block.foliage_transaction_block = foliage_tx
        else:
            block.foliage_transaction_block = None
        return block

    block_at_height_1 = make_header_block(1, is_transaction_block=False)
    block_at_height_0 = make_header_block(0, is_transaction_block=True, timestamp=123456789)

    async def fake_request_header_blocks(_peer: Any, start_height: uint32, end_height: uint32) -> list[Any]:
        requested_ranges.append((int(start_height), int(end_height)))
        if int(start_height) == 1:
            return [block_at_height_1]
        return [block_at_height_0]

    monkeypatch.setattr(wallet_node_module, "request_header_blocks", fake_request_header_blocks)

    timestamp = await wallet_node.get_timestamp_for_height_from_peer(uint32(1), peer)
    assert timestamp == uint64(123456789)
    assert requested_ranges == [(1, 1), (0, 0)]
    cache = wallet_node.get_cache_for_peer(peer)
    assert cache.get_block(uint32(1)) is block_at_height_1
    assert cache.get_height_timestamp(uint32(0)) == uint64(123456789)


@pytest.mark.anyio
async def test_get_timestamp_for_height_from_peer_limits_backtrack(
    root_path_populated_with_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = load_config(root_path_populated_with_config, "config.yaml", "wallet")
    wallet_node = WalletNode(config, root_path_populated_with_config, test_constants)
    start_height = 10_000
    max_backtrack = int(wallet_node.constants.MAX_SUB_SLOT_BLOCKS) * wallet_node.TIMESTAMP_BACKTRACK_SUB_SLOT_MULTIPLIER
    last_allowed_height = start_height - max_backtrack + 1
    requested_heights: list[int] = []

    class CacheWithNonTransactionBlocks:
        def get_height_timestamp(self, height: uint32) -> None:
            return None

        def get_block(self, height: uint32) -> object:
            requested_heights.append(int(height))
            return types.SimpleNamespace(foliage_transaction_block=None)

    monkeypatch.setattr(wallet_node, "get_cache_for_peer", lambda peer: CacheWithNonTransactionBlocks())

    timestamp = await wallet_node.get_timestamp_for_height_from_peer(
        uint32(start_height), cast(WSChiaConnection, object())
    )

    assert timestamp is None
    assert requested_heights == list(range(start_height, start_height - max_backtrack, -1))

    requested_heights.clear()
    timestamp_at_limit = uint64(12_345)

    class CacheWithTransactionBlockAtLimit:
        def get_height_timestamp(self, height: uint32) -> None:
            return None

        def get_block(self, height: uint32) -> object:
            requested_heights.append(int(height))
            foliage_transaction_block = (
                types.SimpleNamespace(timestamp=timestamp_at_limit) if height == last_allowed_height else None
            )
            return types.SimpleNamespace(foliage_transaction_block=foliage_transaction_block)

    monkeypatch.setattr(wallet_node, "get_cache_for_peer", lambda peer: CacheWithTransactionBlockAtLimit())

    assert (
        await wallet_node.get_timestamp_for_height_from_peer(uint32(start_height), cast(WSChiaConnection, object()))
        == timestamp_at_limit
    )
    assert requested_heights == list(range(start_height, start_height - max_backtrack, -1))


@pytest.mark.anyio
async def test_get_timestamp_for_height_from_peer_rejects_wrong_response_height(
    root_path_populated_with_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = load_config(root_path_populated_with_config, "config.yaml", "wallet")
    wallet_node = WalletNode(config, root_path_populated_with_config, test_constants)
    expected_hash = bytes32(b"\x01" * 32)
    peer = cast(WSChiaConnection, types.SimpleNamespace(get_peer_info=lambda: "peer"))
    add_to_blocks = Mock()
    cache = types.SimpleNamespace(
        get_height_timestamp=Mock(return_value=None),
        get_block=Mock(return_value=None),
        add_to_blocks=add_to_blocks,
    )

    async def wrong_height_response(peer: WSChiaConnection, start_height: uint32, end_height: uint32) -> list[object]:
        return [
            types.SimpleNamespace(
                height=uint32(int(start_height) - 1),
                header_hash=expected_hash,
                prev_header_hash=bytes32(b"\x02" * 32),
                foliage_transaction_block=types.SimpleNamespace(timestamp=uint64(12_345)),
            )
        ]

    monkeypatch.setattr(wallet_node, "get_cache_for_peer", lambda peer: cache)
    monkeypatch.setattr("chia.wallet.wallet_node.request_header_blocks", wrong_height_response)

    assert await wallet_node.get_timestamp_for_height_from_peer(uint32(100), peer, expected_hash) is None
    add_to_blocks.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("peak_response", [None, []])
async def test_get_timestamp_for_height_from_peer_rejects_missing_peak_response(
    root_path_populated_with_config: Path, monkeypatch: pytest.MonkeyPatch, peak_response: list[object] | None
) -> None:
    config = load_config(root_path_populated_with_config, "config.yaml", "wallet")
    wallet_node = WalletNode(config, root_path_populated_with_config, test_constants)
    expected_hash = bytes32(b"\x01" * 32)
    peer = cast(WSChiaConnection, types.SimpleNamespace(get_peer_info=lambda: "peer"))
    add_to_blocks = Mock()
    cache = types.SimpleNamespace(
        get_height_timestamp=Mock(return_value=None),
        get_block=Mock(return_value=None),
        add_to_blocks=add_to_blocks,
    )
    requested_heights: list[int] = []

    async def missing_response(peer: WSChiaConnection, start_height: uint32, end_height: uint32) -> list[object] | None:
        requested_heights.append(int(start_height))
        return peak_response

    monkeypatch.setattr(wallet_node, "get_cache_for_peer", lambda peer: cache)
    monkeypatch.setattr("chia.wallet.wallet_node.request_header_blocks", missing_response)

    # An anchored lookup whose peak height returns no block (empty or timeout) must not
    # backtrack with a stale anchor; it returns None after the single failed peak request.
    assert await wallet_node.get_timestamp_for_height_from_peer(uint32(100), peer, expected_hash) is None
    assert requested_heights == [100]
    add_to_blocks.assert_not_called()


@pytest.mark.anyio
async def test_get_timestamp_for_height_from_peer_unanchored_backtracks_past_missing_peak(
    root_path_populated_with_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = load_config(root_path_populated_with_config, "config.yaml", "wallet")
    wallet_node = WalletNode(config, root_path_populated_with_config, test_constants)
    timestamp = uint64(12_345)
    peer = cast(WSChiaConnection, types.SimpleNamespace(get_peer_info=lambda: "peer"))
    add_to_blocks = Mock()
    cache = types.SimpleNamespace(
        get_height_timestamp=Mock(return_value=None),
        get_block=Mock(return_value=None),
        add_to_blocks=add_to_blocks,
    )
    requested_heights: list[int] = []

    async def response(peer: WSChiaConnection, start_height: uint32, end_height: uint32) -> list[object]:
        requested_heights.append(int(start_height))
        if int(start_height) == 100:
            return []
        return [
            types.SimpleNamespace(
                height=uint32(start_height),
                header_hash=bytes32(b"\x05" * 32),
                prev_header_hash=bytes32(b"\x06" * 32),
                foliage_transaction_block=types.SimpleNamespace(timestamp=timestamp),
            )
        ]

    monkeypatch.setattr(wallet_node, "get_cache_for_peer", lambda peer: cache)
    monkeypatch.setattr("chia.wallet.wallet_node.request_header_blocks", response)

    # Without an anchor an empty peak response is not fatal: the lookup keeps backtracking
    # toward an older transaction block, so the anchored short-circuit must not apply here.
    assert await wallet_node.get_timestamp_for_height_from_peer(uint32(100), peer) == timestamp
    assert requested_heights == [100, 99]


@pytest.mark.anyio
async def test_get_timestamp_for_height_from_peer_rejects_multiple_response_blocks(
    root_path_populated_with_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = load_config(root_path_populated_with_config, "config.yaml", "wallet")
    wallet_node = WalletNode(config, root_path_populated_with_config, test_constants)
    expected_hash = bytes32(b"\x01" * 32)
    peer = cast(WSChiaConnection, types.SimpleNamespace(get_peer_info=lambda: "peer"))
    add_to_blocks = Mock()
    cache = types.SimpleNamespace(
        get_height_timestamp=Mock(return_value=None),
        get_block=Mock(return_value=None),
        add_to_blocks=add_to_blocks,
    )

    async def multiple_block_response(peer: WSChiaConnection, start_height: uint32, end_height: uint32) -> list[object]:
        return [
            types.SimpleNamespace(
                height=uint32(start_height),
                header_hash=expected_hash,
                prev_header_hash=bytes32(b"\x02" * 32),
                foliage_transaction_block=None,
            ),
            types.SimpleNamespace(
                height=uint32(start_height),
                header_hash=expected_hash,
                prev_header_hash=bytes32(b"\x03" * 32),
                foliage_transaction_block=types.SimpleNamespace(timestamp=uint64(12_345)),
            ),
        ]

    monkeypatch.setattr(wallet_node, "get_cache_for_peer", lambda peer: cache)
    monkeypatch.setattr("chia.wallet.wallet_node.request_header_blocks", multiple_block_response)

    assert await wallet_node.get_timestamp_for_height_from_peer(uint32(100), peer, expected_hash) is None
    add_to_blocks.assert_not_called()


@pytest.mark.anyio
async def test_get_timestamp_for_height_from_peer_validates_backtrack_chain(
    root_path_populated_with_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = load_config(root_path_populated_with_config, "config.yaml", "wallet")
    wallet_node = WalletNode(config, root_path_populated_with_config, test_constants)
    top_hash = bytes32(b"\x01" * 32)
    parent_hash = bytes32(b"\x02" * 32)
    timestamp = uint64(12_345)
    peer = cast(WSChiaConnection, types.SimpleNamespace(get_peer_info=lambda: "peer"))
    ns = types.SimpleNamespace
    add_to_blocks = Mock()
    cache = types.SimpleNamespace(
        get_height_timestamp=Mock(return_value=uint64(99_999)),
        get_block=Mock(return_value=None),
        add_to_blocks=add_to_blocks,
    )
    top_block = ns(
        height=uint32(100), header_hash=top_hash, prev_header_hash=parent_hash, foliage_transaction_block=None
    )
    tx_foliage = types.SimpleNamespace(timestamp=timestamp)
    parent_block = ns(
        height=uint32(99), header_hash=parent_hash, foliage_transaction_block=tx_foliage
    )  # pragma: no cover

    monkeypatch.setattr(wallet_node, "get_cache_for_peer", lambda peer: cache)
    request_header_blocks_mock = AsyncMock(side_effect=[[top_block], [parent_block]])
    monkeypatch.setattr("chia.wallet.wallet_node.request_header_blocks", request_header_blocks_mock)

    assert await wallet_node.get_timestamp_for_height_from_peer(uint32(100), peer, top_hash) == timestamp
    assert add_to_blocks.call_count == 2
    add_to_blocks.assert_called()

    add_to_blocks.reset_mock()
    wrong_parent_hash = bytes32(b"\x04" * 32)
    wrong_parent_block = ns(  # pragma: no cover
        height=uint32(99), header_hash=wrong_parent_hash, foliage_transaction_block=tx_foliage
    )
    request_header_blocks_mock.reset_mock(side_effect=True)
    request_header_blocks_mock.side_effect = [[top_block], [wrong_parent_block]]

    assert await wallet_node.get_timestamp_for_height_from_peer(uint32(100), peer, top_hash) is None
    assert add_to_blocks.call_count == 1


@pytest.mark.anyio
async def test_get_timestamp_for_height_from_peer_refetches_stale_cached_block(
    root_path_populated_with_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = load_config(root_path_populated_with_config, "config.yaml", "wallet")
    wallet_node = WalletNode(config, root_path_populated_with_config, test_constants)
    top_hash = bytes32(b"\x01" * 32)
    parent_hash = bytes32(b"\x02" * 32)
    stale_hash = bytes32(b"\x03" * 32)
    timestamp = uint64(12_345)
    peer = cast(WSChiaConnection, types.SimpleNamespace(get_peer_info=lambda: "peer"))
    ns = types.SimpleNamespace
    add_to_blocks = Mock()
    stale_block = ns(
        height=uint32(100),
        header_hash=stale_hash,
        prev_header_hash=bytes32(b"\x04" * 32),
        foliage_transaction_block=ns(timestamp=uint64(99_999)),
    )
    cache = types.SimpleNamespace(
        get_height_timestamp=Mock(return_value=None),
        get_block=Mock(side_effect=[stale_block, None]),
        add_to_blocks=add_to_blocks,
    )
    top_block = ns(  # pragma: no cover
        height=uint32(100), header_hash=top_hash, prev_header_hash=parent_hash, foliage_transaction_block=None
    )
    parent_block = ns(height=uint32(99), header_hash=parent_hash, foliage_transaction_block=ns(timestamp=timestamp))

    monkeypatch.setattr(wallet_node, "get_cache_for_peer", lambda peer: cache)
    monkeypatch.setattr(
        "chia.wallet.wallet_node.request_header_blocks", AsyncMock(side_effect=[[top_block], [parent_block]])
    )

    assert await wallet_node.get_timestamp_for_height_from_peer(uint32(100), peer, top_hash) == timestamp
    assert add_to_blocks.call_count == 2


def test_peer_request_cache_replaces_height_timestamp() -> None:
    cache = PeerRequestCache()
    stale_timestamp = uint64(99_999)
    replacement_timestamp = uint64(12_345)

    stale_transaction_block = cast(
        HeaderBlock,
        types.SimpleNamespace(
            height=uint32(100),
            is_transaction_block=True,
            foliage_transaction_block=types.SimpleNamespace(timestamp=stale_timestamp),
        ),
    )
    replacement_non_transaction_block = cast(
        HeaderBlock,
        types.SimpleNamespace(height=uint32(100), is_transaction_block=False, foliage_transaction_block=None),
    )
    replacement_transaction_block = cast(
        HeaderBlock,
        types.SimpleNamespace(
            height=uint32(100),
            is_transaction_block=True,
            foliage_transaction_block=types.SimpleNamespace(timestamp=replacement_timestamp),
        ),
    )

    cache.add_to_blocks(stale_transaction_block)
    assert cache.get_height_timestamp(uint32(100)) == stale_timestamp

    cache.add_to_blocks(replacement_non_transaction_block)
    assert cache.get_height_timestamp(uint32(100)) is None

    cache.add_to_blocks(replacement_transaction_block)
    assert cache.get_height_timestamp(uint32(100)) == replacement_timestamp


@pytest.mark.anyio
async def test_new_peak_wallet_anchors_timestamp_lookup_to_peak_hash(
    root_path_populated_with_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = load_config(root_path_populated_with_config, "config.yaml", "wallet")
    wallet_node = WalletNode(config, root_path_populated_with_config, test_constants)
    peak_hash = bytes32(b"\x01" * 32)

    class Blockchain:
        async def get_peak_block(self) -> None:
            return None

    class Peer:
        closed = False
        peer_node_id = bytes32(b"\x02" * 32)
        close_time: int | None = None

        async def call_api(self, api: object, request: object) -> wallet_protocol.RespondBlockHeader:
            return cast(
                wallet_protocol.RespondBlockHeader,
                types.SimpleNamespace(
                    header_block=types.SimpleNamespace(
                        header_hash=peak_hash,
                        weight=uint128(100),
                        height=uint32(100),
                    )
                ),
            )

        async def close(self, ban_time: int) -> None:
            self.closed = True
            self.close_time = ban_time

        def get_peer_info(self) -> str:
            return "peer"

    wallet_node._wallet_state_manager = cast(Any, types.SimpleNamespace(blockchain=Blockchain()))
    timestamp_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(wallet_node, "get_timestamp_for_height_from_peer", timestamp_mock)
    monkeypatch.setattr(wallet_node, "is_trusted", lambda peer: False)

    peer = Peer()
    await wallet_node.new_peak_wallet(
        wallet_protocol.NewPeakWallet(peak_hash, uint32(100), uint128(100), uint32(99)),
        cast(WSChiaConnection, peer),
    )

    assert timestamp_mock.await_args is not None
    assert timestamp_mock.await_args.args[2] == peak_hash  # pragma: no cover
    assert peer.closed  # pragma: no cover
    assert peer.close_time == 120  # pragma: no cover


@pytest.mark.limit_consensus_modes(allowed=[ConsensusMode.HARD_FORK_2_0])
@pytest.mark.standard_block_tools
@pytest.mark.anyio
async def test_request_fee_estimates(simulator_and_wallet: OldSimulatorsAndWallets, self_hostname: str) -> None:
    [full_node_api], [(wallet_node, wallet_server)], _ = simulator_and_wallet

    await wallet_server.start_client(PeerInfo(self_hostname, full_node_api.server.get_port()), None)
    full_node_peer = next(iter(wallet_server.all_connections.values()))

    now_utc = int(time.time())
    time_targets = [uint64(now_utc)]
    estimates: FeeEstimateGroup = await wallet_node.request_fee_estimates(full_node_peer, time_targets)

    assert estimates.error is None
    assert len(estimates.estimates) == 1
    assert estimates.estimates[0].time_target == uint64(now_utc)
    assert estimates.estimates[0].error is None
    assert int(estimates.estimates[0].estimated_fee_rate.mojos_per_clvm_cost) >= 0

    # test failure in wallet_node.py request_fee_estimates
    async def request_fee_estimates(self: Self, request: wallet_protocol.RequestFeeEstimates) -> Message:
        return Message(uint8(ProtocolMessageTypes.respond_fee_estimates.value), None, b"")

    assert full_node_api.full_node._server is not None
    fn_connection = full_node_api.full_node._server.get_connections()[0]
    with patch_request_handler(api=fn_connection.api, handler=request_fee_estimates):
        with pytest.raises(PeerRequestException, match="Failed to get fee estimates from full node"):
            await wallet_node.request_fee_estimates(full_node_peer, time_targets)

    # test respond_fee_estimates
    unsolicited = make_msg(
        ProtocolMessageTypes.respond_fee_estimates,
        wallet_protocol.RespondFeeEstimates(FeeEstimateGroup(error=None, estimates=[])),
    )
    await full_node_peer.incoming_queue.put(unsolicited)
    await time_out_assert(5, lambda: full_node_peer.incoming_queue.qsize() == 0)


@pytest.mark.anyio
async def test_unique_puzzle_hash_subscriptions(simulator_and_wallet: OldSimulatorsAndWallets) -> None:
    _, [(node, _)], _ = simulator_and_wallet
    puzzle_hashes = await node.get_puzzle_hashes_to_subscribe()
    assert len(puzzle_hashes) > 1
    assert len(set(puzzle_hashes)) == len(puzzle_hashes)


def make_backtrack_test_node(height: int, *, has_peak: bool = False) -> WalletNode:
    node = WalletNode(
        config={"trusted_peers": {}},
        root_path=Path(".chia_wallet_node_tests_root"),
        constants=test_constants,
    )
    mock_chain = MagicMock()
    mock_chain.contains_block = MagicMock(return_value=False)
    if has_peak:
        peak_block = MagicMock()
        peak_block.height = uint32(height)
        peak_block.weight = uint128(height * 1000)
        mock_chain.get_peak_block = AsyncMock(return_value=peak_block)
    else:
        mock_chain.get_peak_block = AsyncMock(return_value=None)
    mock_chain.get_finished_sync_up_to = AsyncMock(return_value=uint32(height))
    mock_chain.add_block = AsyncMock(return_value=(AddBlockResult.INVALID_BLOCK, "invalid test block"))
    mock_wsm = MagicMock()
    mock_wsm.blockchain = mock_chain
    mock_wsm.lock = asyncio.Lock()
    node._wallet_state_manager = mock_wsm
    setattr(node, "update_ui", AsyncMock())
    return node


def _test_hash_for_height(h: int) -> bytes32:
    return bytes32(h.to_bytes(32, "big"))


def make_backtrack_test_peer() -> Any:
    async def mock_call_api(_api_func: object, request: Any, **_kwargs: object) -> object:
        h = int(request.height)
        response = MagicMock(spec=wallet_protocol.RespondBlockHeader)
        hb = MagicMock()
        hb.height = uint32(h)
        hb.header_hash = _test_hash_for_height(h)
        hb.prev_header_hash = _test_hash_for_height(h - 1) if h > 0 else bytes32(b"\xff" * 32)
        hb.weight = uint128(h * 1000)
        hb.foliage_transaction_block = None
        response.header_block = hb
        return response

    peer = MagicMock()
    peer.call_api = AsyncMock(side_effect=mock_call_api)
    peer.close = AsyncMock()
    peer.peer_info = MagicMock()
    peer.peer_info.host = "attacker.example"
    return peer


def make_header(height: int, prev_hash: bytes32, header_hash: bytes32) -> Any:
    hb = MagicMock()
    hb.height = uint32(height)
    hb.prev_header_hash = prev_hash
    hb.header_hash = header_hash
    hb.weight = uint128(height * 1000)
    return hb


def patch_rollback(node: WalletNode) -> list[int]:
    calls: list[int] = []

    async def _capture(fork_height: int, cache: Any | None = None) -> None:
        calls.append(int(fork_height))

    setattr(node, "perform_atomic_rollback", _capture)
    return calls


@pytest.mark.anyio
@pytest.mark.parametrize(
    "node_height",
    [500, 750, 1500],
    ids=["just_over_threshold", "above_threshold", "well_above_threshold"],
)
async def test_wallet_short_sync_backtrack_cap_exceeded_returns_none(node_height: int) -> None:
    node = make_backtrack_test_node(height=node_height, has_peak=True)
    peer = make_backtrack_test_peer()
    rollback_calls = patch_rollback(node)
    header = make_header(node_height + 1, _test_hash_for_height(node_height), _test_hash_for_height(node_height + 1))
    peak_hb = await node.wallet_state_manager.blockchain.get_peak_block()
    result = await node.wallet_short_sync_backtrack(peak_hb, header, peer)
    assert result is None
    assert rollback_calls == []
    assert cast(Any, node.wallet_state_manager.blockchain.add_block).await_count == 0
    peer.close.assert_not_awaited()


@pytest.mark.anyio
async def test_wallet_short_sync_backtrack_stops_at_threshold() -> None:
    node = make_backtrack_test_node(height=500, has_peak=True)
    peer = make_backtrack_test_peer()
    header = make_header(501, _test_hash_for_height(500), _test_hash_for_height(501))
    peak_hb = await node.wallet_state_manager.blockchain.get_peak_block()
    await node.wallet_short_sync_backtrack(peak_hb, header, peer)
    assert peer.call_api.await_count == node.LONG_SYNC_THRESHOLD
    peer.close.assert_not_awaited()


@pytest.mark.anyio
async def test_wallet_short_sync_backtrack_initial_sync_no_cap() -> None:
    """Initial sync (peak is None) should backtrack to genesis without hitting the cap,
    since the chain is bounded by WEIGHT_PROOF_RECENT_BLOCKS and there is no existing
    state to protect."""
    node = make_backtrack_test_node(height=400, has_peak=False)
    rollback_calls = patch_rollback(node)
    setattr(node.wallet_state_manager.blockchain, "add_block", AsyncMock(return_value=(AddBlockResult.NEW_PEAK, None)))

    peer = make_backtrack_test_peer()
    header = make_header(401, _test_hash_for_height(400), _test_hash_for_height(401))
    peak_hb = await node.wallet_state_manager.blockchain.get_peak_block()
    result = await node.wallet_short_sync_backtrack(peak_hb, header, peer)
    assert result == 0
    assert rollback_calls == []
    assert peer.call_api.await_count == 401


@pytest.mark.anyio
async def test_wallet_short_sync_backtrack_short_chain_no_cap() -> None:
    """On a short chain (height < WEIGHT_PROOF_RECENT_BLOCKS) with existing state,
    backtrack beyond LONG_SYNC_THRESHOLD succeeds without hitting the cap.
    Chain height is the natural bound."""
    node = make_backtrack_test_node(height=400, has_peak=True)
    rollback_calls = patch_rollback(node)
    setattr(node.wallet_state_manager.blockchain, "add_block", AsyncMock(return_value=(AddBlockResult.NEW_PEAK, None)))

    peer = make_backtrack_test_peer()
    header = make_header(401, _test_hash_for_height(400), _test_hash_for_height(401))
    peak_hb = await node.wallet_state_manager.blockchain.get_peak_block()
    result = await node.wallet_short_sync_backtrack(peak_hb, header, peer)
    assert result == 0
    assert peer.call_api.await_count == 401
    assert peer.call_api.await_count > node.LONG_SYNC_THRESHOLD
    peer.close.assert_not_awaited()
    assert rollback_calls == [0]


@pytest.mark.anyio
async def test_wallet_short_sync_backtrack_rollback_when_peak_exists_and_reaches_genesis() -> None:
    """When the wallet has existing state (peak is not None) and backtrack reaches genesis
    without finding a known block, the wallet MUST roll back to genesis (fork_height=0).
    Regression test for bugbot finding: should_skip_rollback was unconditionally True
    at genesis, skipping rollback even when stale state existed."""
    node = make_backtrack_test_node(height=100, has_peak=True)
    rollback_calls = patch_rollback(node)
    setattr(
        node.wallet_state_manager.blockchain,
        "add_block",
        AsyncMock(return_value=(AddBlockResult.NEW_PEAK, None)),
    )

    peer = make_backtrack_test_peer()
    header = make_header(101, _test_hash_for_height(100), _test_hash_for_height(101))
    peak_hb = await node.wallet_state_manager.blockchain.get_peak_block()
    result = await node.wallet_short_sync_backtrack(peak_hb, header, peer)
    assert result == 0
    assert rollback_calls == [0], "Should roll back to genesis when peak exists but no known blocks found"


@pytest.mark.anyio
async def test_wallet_short_sync_backtrack_shutdown_before_backtrack() -> None:
    node = make_backtrack_test_node(height=50)
    peer = make_backtrack_test_peer()
    node._shut_down = True
    setattr(node, "perform_atomic_rollback", AsyncMock())
    header = make_header(51, _test_hash_for_height(50), _test_hash_for_height(51))
    peak_hb = await node.wallet_state_manager.blockchain.get_peak_block()
    with pytest.raises(RuntimeError, match="Shutdown requested during wallet backtrack sync"):
        await node.wallet_short_sync_backtrack(peak_hb, header, peer)
    assert cast(Any, node.perform_atomic_rollback).await_count == 0
    assert cast(Any, node.wallet_state_manager.blockchain.add_block).await_count == 0


@pytest.mark.anyio
async def test_wallet_short_sync_backtrack_rejects_discontinuous_chain() -> None:
    node = make_backtrack_test_node(height=10)
    rollback_calls = patch_rollback(node)

    requested_heights: list[int] = []
    known_prev = bytes32(b"\x10" * 32)
    bad_prev = bytes32(b"\x11" * 32)

    def contains_block(header_hash: bytes32) -> bool:
        return header_hash == known_prev

    setattr(node.wallet_state_manager.blockchain, "contains_block", MagicMock(side_effect=contains_block))

    async def mock_call_api(_api_func: object, request: Any, **_kwargs: object) -> object:
        requested_heights.append(int(request.height))
        response = MagicMock(spec=wallet_protocol.RespondBlockHeader)
        hb = MagicMock()
        hb.height = uint32(request.height)
        hb.header_hash = bytes32(b"\x12" * 32)
        hb.prev_header_hash = known_prev
        hb.weight = uint128(request.height * 1000)
        hb.foliage_transaction_block = None
        response.header_block = hb
        return response

    peer = MagicMock()
    peer.call_api = AsyncMock(side_effect=mock_call_api)
    peer.close = AsyncMock()
    peer.peer_info = MagicMock()
    peer.peer_info.host = "attacker.example"
    header = make_header(3, bad_prev, bytes32(b"\x13" * 32))
    peak_hb = await node.wallet_state_manager.blockchain.get_peak_block()
    result = await node.wallet_short_sync_backtrack(peak_hb, header, peer)
    assert result is None
    assert rollback_calls == []
    assert cast(Any, node.wallet_state_manager.blockchain.add_block).await_count == 0
    assert requested_heights == [2]
    peer.close.assert_awaited_once()


@pytest.mark.anyio
async def test_wallet_short_sync_backtrack_happy_path_connected_chain() -> None:
    node = make_backtrack_test_node(height=10)
    rollback_calls = patch_rollback(node)
    setattr(node.wallet_state_manager.blockchain, "add_block", AsyncMock(return_value=(AddBlockResult.NEW_PEAK, None)))

    h2_hash = bytes32(b"\x21" * 32)
    known_prev = bytes32(b"\x22" * 32)

    def contains_block(header_hash: bytes32) -> bool:
        return header_hash == known_prev

    setattr(node.wallet_state_manager.blockchain, "contains_block", MagicMock(side_effect=contains_block))

    async def mock_call_api(_api_func: object, request: Any, **_kwargs: object) -> object:
        response = MagicMock(spec=wallet_protocol.RespondBlockHeader)
        hb = MagicMock()
        hb.height = uint32(request.height)
        hb.header_hash = h2_hash
        hb.prev_header_hash = known_prev
        hb.weight = uint128(request.height * 1000)
        hb.foliage_transaction_block = None
        response.header_block = hb
        return response

    peer = MagicMock()
    peer.call_api = AsyncMock(side_effect=mock_call_api)
    peer.peer_info = MagicMock()
    peer.peer_info.host = "good.example"
    header = make_header(3, h2_hash, bytes32(b"\x23" * 32))
    peak_hb = await node.wallet_state_manager.blockchain.get_peak_block()
    result = await node.wallet_short_sync_backtrack(peak_hb, header, peer)
    assert result == 1
    assert rollback_calls == [1]
    assert cast(Any, node.wallet_state_manager.blockchain.add_block).await_count == 2


@pytest.mark.anyio
async def test_wallet_short_sync_backtrack_genesis_unanchored_skips_rollback() -> None:
    node = make_backtrack_test_node(height=20)
    rollback_calls = patch_rollback(node)
    setattr(node.wallet_state_manager.blockchain, "add_block", AsyncMock(return_value=(AddBlockResult.NEW_PEAK, None)))
    setattr(node.wallet_state_manager.blockchain, "contains_block", MagicMock(return_value=False))

    h1_hash = bytes32(b"\x31" * 32)
    h0_hash = bytes32(b"\x32" * 32)
    unknown_prev = bytes32(b"\x33" * 32)

    async def mock_call_api(_api_func: object, request: Any, **_kwargs: object) -> object:
        response = MagicMock(spec=wallet_protocol.RespondBlockHeader)
        hb = MagicMock()
        hb.height = uint32(request.height)
        hb.weight = uint128(request.height * 1000)
        hb.foliage_transaction_block = None
        if int(request.height) == 1:
            hb.header_hash = h1_hash
            hb.prev_header_hash = h0_hash
        else:
            hb.header_hash = h0_hash
            hb.prev_header_hash = unknown_prev
        response.header_block = hb
        return response

    peer = MagicMock()
    peer.call_api = AsyncMock(side_effect=mock_call_api)
    peer.peer_info = MagicMock()
    peer.peer_info.host = "genesis.example"
    header = make_header(2, h1_hash, bytes32(b"\x34" * 32))
    peak_hb = await node.wallet_state_manager.blockchain.get_peak_block()
    result = await node.wallet_short_sync_backtrack(peak_hb, header, peer)
    assert result == 0
    assert rollback_calls == []
    assert cast(Any, node.wallet_state_manager.blockchain.add_block).await_count == 3


@pytest.mark.anyio
async def test_sync_from_untrusted_close_to_peak_returns_false_on_backtrack_cap() -> None:
    """sync_from_untrusted_close_to_peak must return False when
    wallet_short_sync_backtrack returns None (cap exceeded), without
    proceeding to subscriptions or block processing."""
    node = make_backtrack_test_node(height=500, has_peak=True)
    peer = MagicMock()
    peer.peer_node_id = bytes32(b"\x66" * 32)
    peer.peer_info = MagicMock()
    peer.peer_info.host = "cap-test.example"

    new_peak_hb = MagicMock()
    new_peak_hb.height = uint32(505)
    new_peak_hb.weight = uint128(999_999)

    setattr(node, "wallet_short_sync_backtrack", AsyncMock(return_value=None))

    result = await node.sync_from_untrusted_close_to_peak(new_peak_hb, peer)
    assert result is False
    peak_hb = cast(Any, node.wallet_state_manager.blockchain.get_peak_block).return_value
    cast(Any, node.wallet_short_sync_backtrack).assert_awaited_once_with(peak_hb, new_peak_hb, peer)


@pytest.mark.anyio
async def test_new_peak_from_untrusted_synced_stale_weight_does_not_fallback() -> None:
    """When already synced and not far behind, if sync_from_untrusted_close_to_peak
    returns False due to stale/equal weight, we must NOT fall through to
    long_sync_from_untrusted.  Regression test for bugbot finding #4."""
    node = make_backtrack_test_node(height=1050, has_peak=True)
    peer = MagicMock()
    peer.peer_node_id = bytes32(b"\x77" * 32)
    peer.get_peer_info.return_value = "peer-info"
    peer.closed = False
    node.synced_peers.add(peer.peer_node_id)

    setattr(node, "sync_from_untrusted_close_to_peak", AsyncMock(return_value=False))
    setattr(node, "long_sync_from_untrusted", AsyncMock())

    new_peak_hb = MagicMock()
    new_peak_hb.height = uint32(1055)
    new_peak_hb.weight = uint128(5_000)

    result = await node.new_peak_from_untrusted(new_peak_hb, peer)
    assert result is False
    cast(Any, node.sync_from_untrusted_close_to_peak).assert_awaited_once_with(new_peak_hb, peer)
    cast(Any, node.long_sync_from_untrusted).assert_not_awaited()
    assert peer.peer_node_id in node.synced_peers


@pytest.mark.anyio
async def test_new_peak_from_untrusted_closed_peer_does_not_fallback() -> None:
    """When sync_from_untrusted_close_to_peak returns False because
    wallet_short_sync_backtrack closed the peer, new_peak_from_untrusted must
    return False immediately and NOT fall through to long_sync_from_untrusted
    with a dead connection."""
    node = make_backtrack_test_node(height=1050, has_peak=True)
    peak_block = cast(Any, node.wallet_state_manager.blockchain.get_peak_block).return_value
    peak_block.weight = uint128(1_000)

    peer = MagicMock()
    peer.peer_node_id = bytes32(b"\x99" * 32)
    peer.get_peer_info.return_value = "peer-info"
    peer.closed = True
    node.synced_peers.add(peer.peer_node_id)

    setattr(node, "sync_from_untrusted_close_to_peak", AsyncMock(return_value=False))
    setattr(node, "long_sync_from_untrusted", AsyncMock())

    new_peak_hb = MagicMock()
    new_peak_hb.height = uint32(1055)
    new_peak_hb.weight = uint128(50_000)

    result = await node.new_peak_from_untrusted(new_peak_hb, peer)
    assert result is False
    cast(Any, node.long_sync_from_untrusted).assert_not_awaited()


@pytest.mark.anyio
async def test_new_peak_from_untrusted_synced_fallback_removes_from_synced_peers() -> None:
    """When a synced peer's short sync fails (backtrack cap hit) but has higher
    weight, the peer must be removed from synced_peers before falling through
    to long_sync to prevent premature set_finished_sync_up_to."""
    node = make_backtrack_test_node(height=1050, has_peak=True)
    peak_block = cast(Any, node.wallet_state_manager.blockchain.get_peak_block).return_value
    peak_block.weight = uint128(1_000)

    peer = MagicMock()
    peer.peer_node_id = bytes32(b"\x88" * 32)
    peer.get_peer_info.return_value = "peer-info"
    peer.close = AsyncMock()
    peer.closed = False
    node.synced_peers.add(peer.peer_node_id)

    setattr(node, "sync_from_untrusted_close_to_peak", AsyncMock(return_value=False))
    setattr(node, "long_sync_from_untrusted", AsyncMock())

    new_peak_hb = MagicMock()
    new_peak_hb.height = uint32(1055)
    new_peak_hb.weight = uint128(50_000)

    result = await node.new_peak_from_untrusted(new_peak_hb, peer)
    assert result is True
    assert peer.peer_node_id not in node.synced_peers
    cast(Any, node.long_sync_from_untrusted).assert_awaited_once()


@pytest.mark.anyio
async def test_cap_hit_single_peer_triggers_primary_sync() -> None:
    """Single peer in synced_peers. Cap hit -> peer discarded -> synced_peers empty ->
    long_sync_from_untrusted called with syncing=True (primary sync mode)."""
    node = make_backtrack_test_node(height=1050, has_peak=True)
    peak_block = cast(Any, node.wallet_state_manager.blockchain.get_peak_block).return_value
    peak_block.weight = uint128(1_000)

    peer = MagicMock()
    peer.peer_node_id = bytes32(b"\xaa" * 32)
    peer.get_peer_info.return_value = "peer-info"
    peer.close = AsyncMock()
    peer.closed = False
    node.synced_peers.add(peer.peer_node_id)

    setattr(node, "sync_from_untrusted_close_to_peak", AsyncMock(return_value=False))
    setattr(node, "long_sync_from_untrusted", AsyncMock())

    new_peak_hb = MagicMock()
    new_peak_hb.height = uint32(1055)
    new_peak_hb.weight = uint128(50_000)

    result = await node.new_peak_from_untrusted(new_peak_hb, peer)
    assert result is True
    assert peer.peer_node_id not in node.synced_peers
    assert len(node.synced_peers) == 0
    cast(Any, node.long_sync_from_untrusted).assert_awaited_once_with(True, new_peak_hb, peer)


@pytest.mark.anyio
async def test_cap_hit_multi_peer_triggers_secondary_sync() -> None:
    """Two peers in synced_peers. Cap hit on one -> that peer discarded -> other peer
    remains -> long_sync_from_untrusted called with syncing=False (secondary sync mode)."""
    node = make_backtrack_test_node(height=1050, has_peak=True)
    peak_block = cast(Any, node.wallet_state_manager.blockchain.get_peak_block).return_value
    peak_block.weight = uint128(1_000)

    peer = MagicMock()
    peer.peer_node_id = bytes32(b"\xbb" * 32)
    peer.get_peer_info.return_value = "peer-info"
    peer.close = AsyncMock()
    peer.closed = False
    node.synced_peers.add(peer.peer_node_id)

    other_peer_id = bytes32(b"\xcc" * 32)
    node.synced_peers.add(other_peer_id)

    setattr(node, "sync_from_untrusted_close_to_peak", AsyncMock(return_value=False))
    setattr(node, "long_sync_from_untrusted", AsyncMock())

    new_peak_hb = MagicMock()
    new_peak_hb.height = uint32(1055)
    new_peak_hb.weight = uint128(50_000)

    result = await node.new_peak_from_untrusted(new_peak_hb, peer)
    assert result is True
    assert peer.peer_node_id not in node.synced_peers
    assert other_peer_id in node.synced_peers
    cast(Any, node.long_sync_from_untrusted).assert_awaited_once_with(False, new_peak_hb, peer)


@pytest.mark.limit_consensus_modes(allowed=[ConsensusMode.HARD_FORK_2_0])
@pytest.mark.anyio
@pytest.mark.standard_block_tools
async def test_get_balance(
    simulator_and_wallet: OldSimulatorsAndWallets, self_hostname: str, default_1000_blocks: list[FullBlock]
) -> None:
    [full_node_api], [(wallet_node, wallet_server)], _bt = simulator_and_wallet
    full_node_server = full_node_api.full_node.server

    def wallet_synced() -> bool:
        return full_node_server.node_id in wallet_node.synced_peers

    async def restart_with_fingerprint(fingerprint: int | None) -> None:
        wallet_node._close()
        await wallet_node._await_closed(shutting_down=False)
        await wallet_node._start_with_fingerprint(fingerprint=fingerprint)

    wallet_id = uint32(1)
    initial_fingerprint = wallet_node.logged_in_fingerprint

    # TODO, there is a bug in wallet_short_sync_backtrack which leads to a rollback to 0 (-1 which is another a bug) and
    #       with that to a KeyError when applying the race cache if there are less than WEIGHT_PROOF_RECENT_BLOCKS
    #       blocks but we still have a peak stored in the DB. So we need to add enough blocks for a weight proof here to
    #       be able to restart the wallet in this test.
    await add_blocks_in_batches(default_1000_blocks[:600], full_node_api.full_node)
    # Initially there should be no sync and no balance
    assert not wallet_synced()
    assert await wallet_node.get_balance(wallet_id) == Balance()
    # Generate some funds, get the balance and make sure it's as expected
    await wallet_server.start_client(PeerInfo(self_hostname, full_node_server.get_port()), None)
    await time_out_assert(30, wallet_synced)
    generated_funds = await full_node_api.farm_blocks_to_wallet(
        5, wallet_node.wallet_state_manager.main_wallet, timeout=60
    )
    expected_generated_balance = Balance(
        confirmed_wallet_balance=uint128(generated_funds),
        unconfirmed_wallet_balance=uint128(generated_funds),
        spendable_balance=uint128(generated_funds),
        max_send_amount=uint128(generated_funds),
        unspent_coin_count=uint32(10),
    )
    generated_balance = await wallet_node.get_balance(wallet_id)
    assert generated_balance == expected_generated_balance
    # Load another key without funds, make sure the balance is empty.
    other_key = KeyData.generate()
    assert wallet_node.local_keychain is not None
    wallet_node.local_keychain.add_key(other_key.mnemonic_str())
    await restart_with_fingerprint(other_key.fingerprint)
    assert await wallet_node.get_balance(wallet_id) == Balance()
    # Load the initial fingerprint again and make sure the balance is still what we generated earlier
    await restart_with_fingerprint(initial_fingerprint)
    assert await wallet_node.get_balance(wallet_id) == generated_balance
    # Connect and sync to the full node, generate more funds and test the balance caching
    # TODO, there is a bug in untrusted sync if we try to sync to the same peak as stored in the DB after restart
    #       which leads to a rollback to 0 (-1 which is another a bug) and then to a validation error because the
    #       downloaded weight proof will not be added to the blockchain properly because we still have a peak with the
    #       same weight stored in the DB but without chain data. The 1 block generation below can be dropped if we just
    #       also store the chain data or maybe adjust the weight proof consideration logic in new_valid_weight_proof.
    await full_node_api.farm_blocks_to_puzzlehash(1)
    assert not wallet_synced()
    await wallet_server.start_client(PeerInfo(self_hostname, full_node_server.get_port()), None)
    await time_out_assert(30, wallet_synced)
    generated_funds += await full_node_api.farm_blocks_to_wallet(5, wallet_node.wallet_state_manager.main_wallet)
    expected_more_balance = Balance(
        confirmed_wallet_balance=uint128(generated_funds),
        unconfirmed_wallet_balance=uint128(generated_funds),
        spendable_balance=uint128(generated_funds),
        max_send_amount=uint128(generated_funds),
        unspent_coin_count=uint32(20),
    )
    async with wallet_node.wallet_state_manager.set_sync_mode(uint32(100)):
        # During sync the balance cache should not become updated, so it still should have the old balance here
        assert await wallet_node.get_balance(wallet_id) == expected_generated_balance
    # Now after the sync context the cache should become updated to the newly genertated balance
    assert await wallet_node.get_balance(wallet_id) == expected_more_balance
    # Restart one more time and make sure the balance is still correct after start
    await restart_with_fingerprint(initial_fingerprint)
    assert await wallet_node.get_balance(wallet_id) == expected_more_balance


@pytest.mark.limit_consensus_modes(allowed=[ConsensusMode.HARD_FORK_2_0])
@pytest.mark.anyio
async def test_add_states_from_peer_reorg_failure(
    simulator_and_wallet: OldSimulatorsAndWallets, self_hostname: str, caplog: pytest.LogCaptureFixture
) -> None:
    [full_node_api], [(wallet_node, wallet_server)], _ = simulator_and_wallet
    await wallet_server.start_client(PeerInfo(self_hostname, full_node_api.server.get_port()), None)
    wallet = wallet_node.wallet_state_manager.main_wallet
    await full_node_api.farm_rewards_to_wallet(1, wallet)
    coin_generator = CoinGenerator()
    coin_states = [CoinState(coin_generator.get().coin, None, None)]
    with caplog.at_level(logging.DEBUG):
        full_node_peer = next(iter(wallet_server.all_connections.values()))
        # Close the connection to trigger a state processing failure during reorged coin processing.
        await full_node_peer.close()
        assert not await wallet_node.add_states_from_peer(coin_states, full_node_peer)
        assert "Processing reorged states failed" in caplog.text


@pytest.mark.limit_consensus_modes(allowed=[ConsensusMode.HARD_FORK_2_0])
@pytest.mark.anyio
async def test_add_states_from_peer_untrusted_shutdown(
    simulator_and_wallet: OldSimulatorsAndWallets, self_hostname: str, caplog: pytest.LogCaptureFixture
) -> None:
    [full_node_api], [(wallet_node, wallet_server)], _ = simulator_and_wallet
    await wallet_server.start_client(PeerInfo(self_hostname, full_node_api.server.get_port()), None)
    wallet = wallet_node.wallet_state_manager.main_wallet
    await full_node_api.farm_rewards_to_wallet(1, wallet)
    # Close to trigger the shutdown
    wallet_node._close()
    coin_generator = CoinGenerator()
    # Generate enough coin states to fill up the max number validation/add tasks.
    coin_states = [CoinState(coin_generator.get().coin, uint32(i), uint32(i)) for i in range(3000)]
    with caplog.at_level(logging.INFO):
        assert not await wallet_node.add_states_from_peer(
            coin_states, next(iter(wallet_server.all_connections.values()))
        )
        assert "Terminating receipt and validation due to shut down request" in caplog.text


async def _setup_untrusted_validate_and_add(
    simulator_and_wallet: OldSimulatorsAndWallets,
    self_hostname: str,
    monkeypatch: pytest.MonkeyPatch,
    add_coin_states_side_effect: list[bool],
) -> tuple[WalletNode, WSChiaConnection, AsyncMock]:
    """Connect an untrusted wallet to a simulator full node and stub
    `validate_received_state_from_peer` (always True) and `add_coin_states`
    (returns successive booleans from the supplied list)."""
    [full_node_api], [(wallet_node, wallet_server)], _ = simulator_and_wallet
    await wallet_server.start_client(PeerInfo(self_hostname, full_node_api.server.get_port()), None)
    wallet = wallet_node.wallet_state_manager.main_wallet
    await full_node_api.farm_rewards_to_wallet(1, wallet)
    full_node_peer = next(iter(wallet_server.all_connections.values()))
    assert not wallet_node.is_trusted(full_node_peer)

    async def always_valid(*_: Any) -> bool:
        return True

    monkeypatch.setattr(
        wallet_node,
        "validate_received_state_from_peer",
        types.MethodType(always_valid, wallet_node),
    )

    failing_add_coin_states = AsyncMock(side_effect=add_coin_states_side_effect)
    monkeypatch.setattr(
        wallet_node.wallet_state_manager,
        "add_coin_states",
        failing_add_coin_states,
    )
    return wallet_node, full_node_peer, failing_add_coin_states


@pytest.mark.limit_consensus_modes(allowed=[ConsensusMode.HARD_FORK_2_0])
@pytest.mark.anyio
async def test_add_states_from_peer_untrusted_returns_false_when_add_coin_states_fails(
    simulator_and_wallet: OldSimulatorsAndWallets,
    self_hostname: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pins the untrusted-path contract: a False return from `add_coin_states`
    # must propagate to `add_states_from_peer`'s return value.
    wallet_node, full_node_peer, failing_add_coin_states = await _setup_untrusted_validate_and_add(
        simulator_and_wallet, self_hostname, monkeypatch, add_coin_states_side_effect=[False]
    )

    coin_generator = CoinGenerator()
    # One batch at the untrusted chunk size (10); `created_height` set so we hit
    # the parallel `validate_and_add` path, not the reorged-states fast path.
    coin_states = [CoinState(coin_generator.get().coin, uint32(i + 1), uint32(i + 1)) for i in range(10)]

    with caplog.at_level(logging.ERROR):
        assert not await wallet_node.add_states_from_peer(coin_states, full_node_peer)

    assert failing_add_coin_states.await_count >= 1
    assert "add_coin_states returned False for chunk" in caplog.text
    failed_chunks = re.search(r"(\d+) chunk\(s\) failed to apply", caplog.text)
    assert failed_chunks is not None and int(failed_chunks.group(1)) >= 1


@pytest.mark.limit_consensus_modes(allowed=[ConsensusMode.HARD_FORK_2_0])
@pytest.mark.anyio
async def test_add_states_from_peer_untrusted_returns_false_when_one_of_many_chunks_fails(
    simulator_and_wallet: OldSimulatorsAndWallets,
    self_hostname: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Three parallel chunks (30 states / chunk size 10) with only the middle one
    # failing: pins that one failed chunk among successes still returns False.
    wallet_node, full_node_peer, failing_add_coin_states = await _setup_untrusted_validate_and_add(
        simulator_and_wallet,
        self_hostname,
        monkeypatch,
        add_coin_states_side_effect=[True, False, True],
    )

    coin_generator = CoinGenerator()
    coin_states = [CoinState(coin_generator.get().coin, uint32(i + 1), uint32(i + 1)) for i in range(30)]

    with caplog.at_level(logging.ERROR):
        assert not await wallet_node.add_states_from_peer(coin_states, full_node_peer)

    assert failing_add_coin_states.await_count >= 3
    failed_chunks = re.search(r"(\d+) chunk\(s\) failed to apply", caplog.text)
    assert failed_chunks is not None and int(failed_chunks.group(1)) >= 1


@pytest.mark.limit_consensus_modes(allowed=[ConsensusMode.HARD_FORK_2_0])
@pytest.mark.anyio
async def test_add_states_from_peer_untrusted_returns_false_when_validate_and_add_raises(
    simulator_and_wallet: OldSimulatorsAndWallets,
    self_hostname: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pins the symmetry of the `except Exception` arm: a raised exception in a
    # parallel `validate_and_add` task must propagate to the False return.
    [full_node_api], [(wallet_node, wallet_server)], _ = simulator_and_wallet
    await wallet_server.start_client(PeerInfo(self_hostname, full_node_api.server.get_port()), None)
    wallet = wallet_node.wallet_state_manager.main_wallet
    await full_node_api.farm_rewards_to_wallet(1, wallet)
    full_node_peer = next(iter(wallet_server.all_connections.values()))
    assert not wallet_node.is_trusted(full_node_peer)

    async def always_valid(*_: Any) -> bool:
        return True

    monkeypatch.setattr(
        wallet_node,
        "validate_received_state_from_peer",
        types.MethodType(always_valid, wallet_node),
    )

    raising_add_coin_states = AsyncMock(side_effect=RuntimeError("simulated writer commit failure"))
    monkeypatch.setattr(
        wallet_node.wallet_state_manager,
        "add_coin_states",
        raising_add_coin_states,
    )

    coin_generator = CoinGenerator()
    coin_states = [CoinState(coin_generator.get().coin, uint32(i + 1), uint32(i + 1)) for i in range(10)]

    with caplog.at_level(logging.ERROR):
        assert not await wallet_node.add_states_from_peer(coin_states, full_node_peer)

    assert raising_add_coin_states.await_count >= 1
    assert "validate_and_add failed - exception" in caplog.text
    failed_chunks = re.search(r"(\d+) chunk\(s\) failed to apply", caplog.text)
    assert failed_chunks is not None and int(failed_chunks.group(1)) >= 1


@pytest.mark.limit_consensus_modes(reason="consensus rules irrelevant")
@pytest.mark.anyio
async def test_transaction_send_cache(self_hostname: str, simulator_and_wallet: OldSimulatorsAndWallets) -> None:
    """
    The purpose of this test is to test that calling _resend_queue on the wallet node does not result in resending a
    spend to a peer that has already received that spend and is currently processing it. It also tests that once we
    have heard that the peer rejected the spend, we do NOT resend it to the same peer.
    """
    [full_node_api], [(wallet_node, wallet_server)], _ = simulator_and_wallet

    await wallet_server.start_client(PeerInfo(self_hostname, full_node_api.server.get_port()), None)
    await time_out_assert(5, lambda: len(full_node_api.full_node.server.get_connections()) == 1)
    wallet = wallet_node.wallet_state_manager.main_wallet
    await full_node_api.farm_rewards_to_wallet(1, wallet)

    # Replacing the normal logic a full node has for processing transactions with a function that just logs what it gets
    logged_spends = []

    async def send_transaction(
        self: Self, request: wallet_protocol.SendTransaction, peer: WSChiaConnection, *, test: bool = False
    ) -> Message | None:
        logged_spends.append(request.transaction.name())
        return None

    assert full_node_api.full_node._server is not None
    with patch_request_handler(api=full_node_api.full_node._server.get_connections()[0].api, handler=send_transaction):
        # Generate the transaction
        async with wallet.wallet_state_manager.new_action_scope(DEFAULT_TX_CONFIG, push=True) as action_scope:
            await wallet.generate_signed_transaction([uint64(0)], [bytes32.zeros], action_scope)
        [tx] = action_scope.side_effects.transactions

        # Make sure it is sent to the peer
        await wallet_node._resend_queue()

        def logged_spends_len() -> int:
            return len(logged_spends)

        await time_out_assert(5, logged_spends_len, 1)

        # Make sure queue processing again does not result in another spend
        await wallet_node._resend_queue()
        with pytest.raises(AssertionError):
            await time_out_assert(5, logged_spends_len, 2)

        # Tell the wallet that we received the spend (and it failed)
        msg = make_msg(
            ProtocolMessageTypes.transaction_ack,
            wallet_protocol.TransactionAck(
                tx.name, uint8(MempoolInclusionStatus.FAILED), Err.GENERATOR_RUNTIME_ERROR.name
            ),
        )
        assert simulator_and_wallet[1][0][0]._server is not None
        await simulator_and_wallet[1][0][0]._server.get_connections()[0].incoming_queue.put(msg)

        # Make sure the cache is emptied
        def check_wallet_cache_empty() -> bool:
            return wallet_node._tx_messages_in_progress == {}

        await time_out_assert(5, check_wallet_cache_empty, True)

        # Wait for the rejection to be persisted to sent_to before testing resend behavior
        async def check_sent_to_has_failed() -> bool:
            record = await wallet.wallet_state_manager.tx_store.get_transaction_record(tx.name)
            return record is not None and any(
                status == MempoolInclusionStatus.FAILED.value for _, status, _ in record.sent_to
            )

        await time_out_assert(10, check_sent_to_has_failed, True)

        # Re-process the queue — the peer already rejected it, so it should NOT be resent
        await wallet_node._resend_queue()
        with pytest.raises(AssertionError):
            await time_out_assert(5, logged_spends_len, 2)

    await time_out_assert(5, check_wallet_cache_empty, True)

    # Disconnect from the peer to make sure their entry in the cache is also deleted
    await simulator_and_wallet[1][0][0]._server.get_connections()[0].close(120)
    await time_out_assert(5, check_wallet_cache_empty, True)

    # --- Fee-failure retry on new transaction block ---
    # Reconnect and create a second transaction to test fee-failure retry behavior.
    await wallet_server.start_client(PeerInfo(self_hostname, full_node_api.server.get_port()), None)
    await time_out_assert(5, lambda: len(full_node_api.full_node.server.get_connections()) == 1)
    logged_spends.clear()

    assert full_node_api.full_node._server is not None
    with patch_request_handler(api=full_node_api.full_node._server.get_connections()[0].api, handler=send_transaction):
        async with wallet.wallet_state_manager.new_action_scope(DEFAULT_TX_CONFIG, push=True) as action_scope:
            await wallet.generate_signed_transaction([uint64(0)], [bytes32.zeros], action_scope)
        [tx2] = action_scope.side_effects.transactions

        await wallet_node._resend_queue()
        await time_out_assert(5, logged_spends_len, 1)

        # Ack with a fee error — this is a temporary rejection
        fee_ack = make_msg(
            ProtocolMessageTypes.transaction_ack,
            wallet_protocol.TransactionAck(
                tx2.name, uint8(MempoolInclusionStatus.FAILED), Err.INVALID_FEE_LOW_FEE.name
            ),
        )
        assert simulator_and_wallet[1][0][0]._server is not None
        await simulator_and_wallet[1][0][0]._server.get_connections()[0].incoming_queue.put(fee_ack)
        await time_out_assert(5, check_wallet_cache_empty, True)

        # _resend_queue should NOT resend (peer is in already_sent with FAILED status)
        await wallet_node._resend_queue()
        with pytest.raises(AssertionError):
            await time_out_assert(5, logged_spends_len, 2)

        # But _retry_fee_failed_transactions should resend to the same peer
        await wallet_node._retry_fee_failed_transactions()
        await time_out_assert(5, logged_spends_len, 2)

        # While the message is still in flight, a second retry should skip the peer
        await wallet_node._retry_fee_failed_transactions()
        with pytest.raises(AssertionError):
            await time_out_assert(5, logged_spends_len, 3)

        # When shutting down, _retry_fee_failed_transactions is a no-op
        wallet_node._shut_down = True
        await wallet_node._retry_fee_failed_transactions()
        with pytest.raises(AssertionError):
            await time_out_assert(5, logged_spends_len, 3)
        wallet_node._shut_down = False


class _FakeWalletPeer:
    def __init__(self, peer_node_id: bytes32) -> None:
        self.peer_node_id = peer_node_id
        self.closed = False
        self.protocol_version = Version("0.0.33")
        self.sent_messages: list[Message] = []

    async def send_message(self, msg: Message) -> bool:
        self.sent_messages.append(msg)
        return True

    def get_peer_info(self) -> str:
        return self.peer_node_id.hex()

    async def close(self, ban_time: int = 0) -> None:
        self.closed = True


class _FakeWalletServer:
    def __init__(self) -> None:
        self.connections: list[_FakeWalletPeer] = []
        self.peer_is_trusted = True

    def get_connections(self, node_type: NodeType) -> list[_FakeWalletPeer]:
        return self.connections

    def is_trusted_peer(self, peer: Any, trusted_peers: dict[str, Any]) -> bool:
        return self.peer_is_trusted


class _FakeWalletSyncScope:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: types.TracebackType | None,
    ) -> None:
        return None


_TX_STORE_CONFIG: dict[str, Any] = {
    "network_overrides": {"config": {"testnet": {"address_prefix": "txch"}}},
    "selected_network": "testnet",
}


def _make_resend_test_wallet_node(store: WalletTransactionStore) -> tuple[WalletNode, _FakeWalletServer]:
    wallet_node = WalletNode({"selected_network": "testnet", "testing": True}, Path("."), test_constants)
    server = _FakeWalletServer()
    wallet_node._server = cast(ChiaServer, server)

    async def remove_from_queue(
        sync_scope: Any,
        spendbundle_id: bytes32,
        name: str,
        send_status: MempoolInclusionStatus,
        error: Err | None,
    ) -> None:
        await store.increment_sent(spendbundle_id, name, send_status, error)

    wallet_node._wallet_state_manager = cast(
        Any,
        types.SimpleNamespace(
            tx_store=store,
            lock=asyncio.Lock(),
            new_sync_scope=_FakeWalletSyncScope,
            remove_from_queue=remove_from_queue,
            _dispatch_websocket_event=Mock(),
        ),
    )
    return wallet_node, server


def _make_resend_tx_record(sent_to: list[tuple[str, uint8, str | None]]) -> TransactionRecord:
    spend_bundle = WalletSpendBundle([], G2Element())
    return TransactionRecord(
        confirmed_at_height=uint32(0),
        created_at_time=uint64(1000),
        to_puzzle_hash=bytes32.zeros,
        to_address=encode_puzzle_hash(bytes32.zeros, "txch"),
        amount=uint64(1),
        fee_amount=uint64(0),
        confirmed=False,
        sent=uint32(1),
        spend_bundle=spend_bundle,
        additions=[],
        removals=[],
        wallet_id=uint32(1),
        sent_to=sent_to,
        trade_id=None,
        type=uint32(TransactionType.OUTGOING_TX),
        name=spend_bundle.name(),
        memos={},
        valid_times=ConditionValidTimes(),
    )


def _msg_name_for_tx(tx: TransactionRecord) -> bytes32:
    assert tx.spend_bundle is not None
    msg = make_msg(ProtocolMessageTypes.send_transaction, wallet_protocol.SendTransaction(tx.spend_bundle))
    return std_hash(msg.data)


async def _deliver_transaction_ack(
    wallet_node: WalletNode,
    peer: _FakeWalletPeer,
    tx: TransactionRecord,
    status: MempoolInclusionStatus,
    error: Err | None = None,
) -> None:
    ack = wallet_protocol.TransactionAck(
        tx.name,
        uint8(status.value),
        error.name if error is not None else None,
    )
    await WalletNodeAPI(wallet_node).transaction_ack(ack, cast(WSChiaConnection, peer))


@pytest.mark.anyio
async def test_messages_to_resend_periodic_retry_reoffers_success_peer() -> None:
    peer_success = _FakeWalletPeer(bytes32.random())
    peer_failed = _FakeWalletPeer(bytes32.random())
    tx = _make_resend_tx_record(
        [
            (peer_success.peer_node_id.hex(), uint8(MempoolInclusionStatus.SUCCESS.value), None),
            (
                peer_failed.peer_node_id.hex(),
                uint8(MempoolInclusionStatus.FAILED.value),
                Err.GENERATOR_RUNTIME_ERROR.name,
            ),
        ]
    )
    msg_name = _msg_name_for_tx(tx)

    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, _TX_STORE_CONFIG)
        await store.add_transaction_record(tx)
        wallet_node, server = _make_resend_test_wallet_node(store)
        server.connections = [peer_success, peer_failed]
        wallet_node.last_wallet_tx_resend_time = int(time.time()) - wallet_node.wallet_tx_resend_timeout_secs - 1

        await wallet_node._resend_queue()

        assert len(peer_success.sent_messages) == 1
        assert peer_failed.sent_messages == []
        assert wallet_node._tx_pending_reoffer == {msg_name: {peer_success.peer_node_id}}

        stored = await store.get_transaction_record(tx.name)
        assert stored is not None
        assert stored.sent == tx.sent
        assert stored.sent_to == tx.sent_to

        await _deliver_transaction_ack(wallet_node, peer_success, tx, MempoolInclusionStatus.SUCCESS)
        assert wallet_node._tx_pending_reoffer == {}

        messages = await wallet_node._messages_to_resend()
        assert len(messages) == 1
        _, already_sent = messages[0]
        assert peer_success.peer_node_id in already_sent
        assert peer_failed.peer_node_id in already_sent


@pytest.mark.anyio
async def test_messages_to_resend_retry_without_peers_then_reconnect() -> None:
    peer = _FakeWalletPeer(bytes32.random())
    tx = _make_resend_tx_record([(peer.peer_node_id.hex(), uint8(MempoolInclusionStatus.SUCCESS.value), None)])
    msg_name = _msg_name_for_tx(tx)

    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, _TX_STORE_CONFIG)
        await store.add_transaction_record(tx)
        wallet_node, server = _make_resend_test_wallet_node(store)
        wallet_node.last_wallet_tx_resend_time = int(time.time()) - wallet_node.wallet_tx_resend_timeout_secs - 1

        await wallet_node._resend_queue()

        assert wallet_node.last_wallet_tx_resend_time > 0
        assert wallet_node._tx_pending_reoffer == {msg_name: {peer.peer_node_id}}
        assert peer.sent_messages == []

        server.connections = [peer]
        await wallet_node.on_connect(cast(WSChiaConnection, peer))

        assert len(peer.sent_messages) == 1
        assert wallet_node._tx_pending_reoffer == {msg_name: {peer.peer_node_id}}

        await _deliver_transaction_ack(wallet_node, peer, tx, MempoolInclusionStatus.SUCCESS)
        assert wallet_node._tx_pending_reoffer == {}

        messages = await wallet_node._messages_to_resend()
        assert len(messages) == 1
        _, already_sent = messages[0]
        assert peer.peer_node_id in already_sent


@pytest.mark.anyio
async def test_on_connect_timer_expiry_does_not_starve_other_peers() -> None:
    peer1 = _FakeWalletPeer(bytes32.random())
    peer2 = _FakeWalletPeer(bytes32.random())
    tx = _make_resend_tx_record(
        [
            (peer1.peer_node_id.hex(), uint8(MempoolInclusionStatus.SUCCESS.value), None),
            (peer2.peer_node_id.hex(), uint8(MempoolInclusionStatus.SUCCESS.value), None),
        ]
    )
    msg_name = _msg_name_for_tx(tx)

    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, _TX_STORE_CONFIG)
        await store.add_transaction_record(tx)
        wallet_node, server = _make_resend_test_wallet_node(store)
        server.connections = [peer1, peer2]
        wallet_node.last_wallet_tx_resend_time = int(time.time()) - wallet_node.wallet_tx_resend_timeout_secs - 1

        await wallet_node.on_connect(cast(WSChiaConnection, peer1))

        assert len(peer1.sent_messages) == 1
        assert peer2.sent_messages == []
        assert wallet_node._tx_pending_reoffer == {msg_name: {peer1.peer_node_id, peer2.peer_node_id}}

        await _deliver_transaction_ack(wallet_node, peer1, tx, MempoolInclusionStatus.SUCCESS)
        assert wallet_node._tx_pending_reoffer == {msg_name: {peer2.peer_node_id}}

        messages = await wallet_node._messages_to_resend()
        assert len(messages) == 1
        _, already_sent = messages[0]
        assert peer1.peer_node_id in already_sent
        assert peer2.peer_node_id not in already_sent

        await wallet_node._resend_queue()

        assert len(peer1.sent_messages) == 1
        assert len(peer2.sent_messages) == 1
        assert wallet_node._tx_pending_reoffer == {msg_name: {peer2.peer_node_id}}

        await _deliver_transaction_ack(wallet_node, peer2, tx, MempoolInclusionStatus.SUCCESS)
        assert wallet_node._tx_pending_reoffer == {}

        messages = await wallet_node._messages_to_resend()
        assert len(messages) == 1
        _, already_sent = messages[0]
        assert peer1.peer_node_id in already_sent
        assert peer2.peer_node_id in already_sent


@pytest.mark.anyio
async def test_disconnect_before_ack_reoffers_on_reconnect() -> None:
    peer = _FakeWalletPeer(bytes32.random())
    tx = _make_resend_tx_record([(peer.peer_node_id.hex(), uint8(MempoolInclusionStatus.SUCCESS.value), None)])
    msg_name = _msg_name_for_tx(tx)

    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, _TX_STORE_CONFIG)
        await store.add_transaction_record(tx)
        wallet_node, server = _make_resend_test_wallet_node(store)
        server.connections = [peer]
        wallet_node.last_wallet_tx_resend_time = int(time.time()) - wallet_node.wallet_tx_resend_timeout_secs - 1

        await wallet_node._resend_queue()

        assert len(peer.sent_messages) == 1
        assert wallet_node._tx_pending_reoffer == {msg_name: {peer.peer_node_id}}

        await wallet_node.on_disconnect(cast(WSChiaConnection, peer))
        assert wallet_node._tx_pending_reoffer == {msg_name: {peer.peer_node_id}}

        reconnected_peer = _FakeWalletPeer(peer.peer_node_id)
        server.connections = [reconnected_peer]
        await wallet_node.on_connect(cast(WSChiaConnection, reconnected_peer))

        assert len(reconnected_peer.sent_messages) == 1
        assert wallet_node._tx_pending_reoffer == {msg_name: {peer.peer_node_id}}

        await _deliver_transaction_ack(wallet_node, reconnected_peer, tx, MempoolInclusionStatus.SUCCESS)
        assert wallet_node._tx_pending_reoffer == {}


@pytest.mark.anyio
async def test_untrusted_peer_no_transactions_while_syncing_preserves_pending_reoffer() -> None:
    peer = _FakeWalletPeer(bytes32.random())
    tx = _make_resend_tx_record([(peer.peer_node_id.hex(), uint8(MempoolInclusionStatus.SUCCESS.value), None)])
    msg_name = _msg_name_for_tx(tx)

    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, _TX_STORE_CONFIG)
        await store.add_transaction_record(tx)
        wallet_node, server = _make_resend_test_wallet_node(store)
        server.peer_is_trusted = False
        server.connections = [peer]
        wallet_node.last_wallet_tx_resend_time = int(time.time()) - wallet_node.wallet_tx_resend_timeout_secs - 1

        await wallet_node._resend_queue()

        assert len(peer.sent_messages) == 1
        assert wallet_node._tx_pending_reoffer == {msg_name: {peer.peer_node_id}}

        await _deliver_transaction_ack(
            wallet_node, peer, tx, MempoolInclusionStatus.FAILED, Err.NO_TRANSACTIONS_WHILE_SYNCING
        )
        assert peer.closed
        assert wallet_node._tx_pending_reoffer == {msg_name: {peer.peer_node_id}}
        stored = await store.get_transaction_record(tx.name)
        assert stored is not None
        assert stored.sent == tx.sent
        assert stored.sent_to == tx.sent_to

        await wallet_node.on_disconnect(cast(WSChiaConnection, peer))
        reconnected_peer = _FakeWalletPeer(peer.peer_node_id)
        server.connections = [reconnected_peer]
        await wallet_node.on_connect(cast(WSChiaConnection, reconnected_peer))

        assert len(reconnected_peer.sent_messages) == 1
        assert wallet_node._tx_pending_reoffer == {msg_name: {peer.peer_node_id}}


@pytest.mark.anyio
async def test_pending_ack_preserves_pending_reoffer_until_success() -> None:
    peer = _FakeWalletPeer(bytes32.random())
    tx = _make_resend_tx_record([(peer.peer_node_id.hex(), uint8(MempoolInclusionStatus.SUCCESS.value), None)])
    msg_name = _msg_name_for_tx(tx)

    async with DBConnection(1) as db_wrapper:
        store = await WalletTransactionStore.create(db_wrapper, _TX_STORE_CONFIG)
        await store.add_transaction_record(tx)
        wallet_node, server = _make_resend_test_wallet_node(store)
        server.connections = [peer]
        wallet_node.last_wallet_tx_resend_time = int(time.time()) - wallet_node.wallet_tx_resend_timeout_secs - 1

        await wallet_node._resend_queue()

        assert len(peer.sent_messages) == 1
        assert wallet_node._tx_pending_reoffer == {msg_name: {peer.peer_node_id}}

        await _deliver_transaction_ack(wallet_node, peer, tx, MempoolInclusionStatus.PENDING)
        assert wallet_node._tx_pending_reoffer == {msg_name: {peer.peer_node_id}}
        stored = await store.get_transaction_record(tx.name)
        assert stored is not None
        assert stored.sent_to[-1] == (peer.peer_node_id.hex(), uint8(MempoolInclusionStatus.PENDING.value), None)

        await wallet_node.on_disconnect(cast(WSChiaConnection, peer))
        reconnected_peer = _FakeWalletPeer(peer.peer_node_id)
        server.connections = [reconnected_peer]
        await wallet_node.on_connect(cast(WSChiaConnection, reconnected_peer))

        assert len(reconnected_peer.sent_messages) == 1
        assert wallet_node._tx_pending_reoffer == {msg_name: {peer.peer_node_id}}

        await _deliver_transaction_ack(wallet_node, reconnected_peer, tx, MempoolInclusionStatus.SUCCESS)
        assert wallet_node._tx_pending_reoffer == {}

        messages = await wallet_node._messages_to_resend()
        assert len(messages) == 1
        _, already_sent = messages[0]
        assert peer.peer_node_id in already_sent


@pytest.mark.limit_consensus_modes(reason="consensus rules irrelevant")
@pytest.mark.anyio
async def test_retry_fee_failed_skips_disconnected_and_in_flight(
    self_hostname: str, simulator_and_wallet: OldSimulatorsAndWallets
) -> None:
    """
    Covers the ``continue`` on wallet_node.py line 599 inside
    ``_retry_fee_failed_transactions``, which skips sending when the peer is
    unavailable.  It exercises both branches of the guard condition on line 598
    (``if peer is None or self._tx_message_in_flight(...)``):

    Case 1 — peer disconnected:
        A transaction is sent, receives a fee-error ack (INVALID_FEE_LOW_FEE),
        and then the peer disconnects.  When ``_retry_fee_failed_transactions``
        runs, ``peer_map.get(peer_node_id)`` returns ``None``, so the
        ``continue`` fires and no resend occurs.

    Case 2 — message already in flight:
        A fresh transaction gets a fee-error ack
        (INVALID_FEE_TOO_CLOSE_TO_ZERO), and then the message is manually
        marked as in-flight in ``_tx_messages_in_progress``.  When
        ``_retry_fee_failed_transactions`` runs, ``_tx_message_in_flight()``
        returns ``True``, so the ``continue`` fires and no resend occurs.
    """
    [full_node_api], [(wallet_node, wallet_server)], _ = simulator_and_wallet

    await wallet_server.start_client(PeerInfo(self_hostname, full_node_api.server.get_port()), None)
    await time_out_assert(5, lambda: len(full_node_api.full_node.server.get_connections()) == 1)
    wallet = wallet_node.wallet_state_manager.main_wallet
    await full_node_api.farm_rewards_to_wallet(1, wallet)

    logged_spends: list[bytes32] = []

    async def send_transaction(
        self: Self, request: wallet_protocol.SendTransaction, peer: WSChiaConnection, *, test: bool = False
    ) -> Message | None:
        logged_spends.append(request.transaction.name())
        return None

    def check_wallet_cache_empty() -> bool:
        return wallet_node._tx_messages_in_progress == {}

    assert full_node_api.full_node._server is not None
    with patch_request_handler(api=full_node_api.full_node._server.get_connections()[0].api, handler=send_transaction):
        async with wallet.wallet_state_manager.new_action_scope(DEFAULT_TX_CONFIG, push=True) as action_scope:
            await wallet.generate_signed_transaction([uint64(0)], [bytes32.zeros], action_scope)
        [tx] = action_scope.side_effects.transactions

        await wallet_node._resend_queue()
        await time_out_assert(5, lambda: len(logged_spends), 1)

        fee_ack = make_msg(
            ProtocolMessageTypes.transaction_ack,
            wallet_protocol.TransactionAck(tx.name, uint8(MempoolInclusionStatus.FAILED), Err.INVALID_FEE_LOW_FEE.name),
        )
        assert simulator_and_wallet[1][0][0]._server is not None
        wallet_conn = simulator_and_wallet[1][0][0]._server.get_connections()[0]
        await wallet_conn.incoming_queue.put(fee_ack)
        await time_out_assert(5, check_wallet_cache_empty, True)

        # --- Case 1: peer disconnected -----------------------------------------------
        # Disconnect and call _retry_fee_failed_transactions; the peer is no longer in
        # the connection list so peer_map.get() returns None → continue (line 599).
        await wallet_conn.close(120)
        await wallet_node._retry_fee_failed_transactions()
        with pytest.raises(AssertionError):
            await time_out_assert(5, lambda: len(logged_spends), 2)

    # --- Case 2: message already in flight ----------------------------------------
    # Reconnect, re-create the fee-failed state, then manually mark the message as
    # in-flight so _retry_fee_failed_transactions hits the second branch of line 598.
    await wallet_server.start_client(PeerInfo(self_hostname, full_node_api.server.get_port()), None)
    await time_out_assert(5, lambda: len(full_node_api.full_node.server.get_connections()) == 1)
    logged_spends.clear()

    assert full_node_api.full_node._server is not None
    with patch_request_handler(api=full_node_api.full_node._server.get_connections()[0].api, handler=send_transaction):
        async with wallet.wallet_state_manager.new_action_scope(DEFAULT_TX_CONFIG, push=True) as action_scope:
            await wallet.generate_signed_transaction([uint64(0)], [bytes32.zeros], action_scope)
        [tx2] = action_scope.side_effects.transactions

        await wallet_node._resend_queue()
        await time_out_assert(5, lambda: len(logged_spends), 1)

        fee_ack2 = make_msg(
            ProtocolMessageTypes.transaction_ack,
            wallet_protocol.TransactionAck(
                tx2.name, uint8(MempoolInclusionStatus.FAILED), Err.INVALID_FEE_TOO_CLOSE_TO_ZERO.name
            ),
        )
        assert simulator_and_wallet[1][0][0]._server is not None
        wallet_conn2 = simulator_and_wallet[1][0][0]._server.get_connections()[0]
        await wallet_conn2.incoming_queue.put(fee_ack2)
        await time_out_assert(5, check_wallet_cache_empty, True)

        peer = full_node_api.full_node._server.get_connections()[0]
        sb = tx2.spend_bundle
        assert sb is not None
        msg = make_msg(ProtocolMessageTypes.send_transaction, wallet_protocol.SendTransaction(sb))
        msg_name = std_hash(msg.data)
        wallet_node._tx_messages_in_progress.setdefault(peer.peer_node_id, []).append(msg_name)

        await wallet_node._retry_fee_failed_transactions()
        with pytest.raises(AssertionError):
            await time_out_assert(5, lambda: len(logged_spends), 2)

        wallet_node._tx_messages_in_progress.clear()


@pytest.mark.parametrize(
    "wallet_environments",
    [
        {
            "num_environments": 1,
            "blocks_needed": [1],
        }
    ],
    indirect=True,
)
@pytest.mark.limit_consensus_modes(reason="consensus rules irrelevant")
@pytest.mark.anyio
async def test_transaction_ack_duplicate_without_resend_ignored(
    wallet_environments: WalletTestFramework, caplog: pytest.LogCaptureFixture
) -> None:
    env = wallet_environments.environments[0]
    wallet_node = env.node
    wallet = env.xch_wallet

    # Disable the pending-tx callback so add_pending_transactions doesn't
    # schedule a background _resend_queue task that could repopulate
    # _tx_messages_in_progress between the duplicate acks below. This test
    # is about the dedup gate in transaction_ack, not the resend path.
    wallet_node.wallet_state_manager.pending_tx_callback = None

    async with wallet.wallet_state_manager.new_action_scope(
        wallet.wallet_state_manager.tx_config, push=True
    ) as action_scope:
        await wallet.generate_signed_transaction([uint64(0)], [bytes32.zeros], action_scope)
    [tx] = action_scope.side_effects.transactions

    # Mark the SendTransaction as in-flight directly, the way
    # _send_transaction_message would. Bypassing _resend_queue removes a
    # source of asynchronous interleaving and makes the dedup behavior the
    # only thing under test.
    conn = env.peer_server.get_connections()[0]
    sb = tx.spend_bundle
    assert sb is not None
    send_msg = make_msg(ProtocolMessageTypes.send_transaction, wallet_protocol.SendTransaction(sb))
    msg_name = std_hash(send_msg.data)
    wallet_node._tx_messages_in_progress.setdefault(conn.peer_node_id, []).append(msg_name)

    msg = make_msg(
        ProtocolMessageTypes.transaction_ack,
        wallet_protocol.TransactionAck(tx.name, uint8(MempoolInclusionStatus.FAILED), Err.GENERATOR_RUNTIME_ERROR.name),
    )

    def check_wallet_cache_empty() -> bool:
        return wallet_node._tx_messages_in_progress == {}

    def incoming_queue_empty() -> bool:
        return conn.incoming_queue.qsize() == 0

    # First ack matches the seeded entry: the handler should clear it and
    # update the transaction record.
    await conn.incoming_queue.put(msg)
    await time_out_assert(5, check_wallet_cache_empty, True)

    # The handler clears _tx_messages_in_progress *before* it awaits
    # remove_from_queue(), so an empty cache does not yet imply the record was
    # updated. Wait for the record itself to reflect the processed first ack
    # before capturing the baseline, otherwise we can read a stale sent=0 while
    # the increment is still in flight (consistently observable on Python 3.14).
    async def first_ack_applied() -> bool:
        rec = await wallet_node.wallet_state_manager.get_transaction(tx.name)
        return rec is not None and rec.sent == 1

    await time_out_assert(5, first_ack_applied, True)

    first_tx_record = await wallet_node.wallet_state_manager.get_transaction(tx.name)
    assert first_tx_record is not None
    first_sent = first_tx_record.sent
    first_sent_to = first_tx_record.sent_to.copy()
    first_confirmed = first_tx_record.confirmed

    # Duplicate acks without another send should all be ignored.
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="chia.wallet.wallet_node"):
        for _ in range(10):
            await conn.incoming_queue.put(msg)
            await time_out_assert(5, incoming_queue_empty, True)
            await time_out_assert(5, check_wallet_cache_empty, True)

    second_tx_record = await wallet_node.wallet_state_manager.get_transaction(tx.name)
    assert second_tx_record is not None
    assert second_tx_record.sent == first_sent
    assert second_tx_record.sent_to == first_sent_to
    assert second_tx_record.confirmed == first_confirmed
    assert caplog.text.count("Ignoring unsolicited transaction ack") == 10


@pytest.mark.limit_consensus_modes(reason="consensus rules irrelevant")
@pytest.mark.anyio
async def test_wallet_node_bad_coin_state_ignore(
    self_hostname: str, simulator_and_wallet: OldSimulatorsAndWallets, monkeypatch: pytest.MonkeyPatch
) -> None:
    [full_node_api], [(wallet_node, wallet_server)], _ = simulator_and_wallet

    await wallet_server.start_client(PeerInfo(self_hostname, full_node_api.server.get_port()), None)
    await time_out_assert(5, lambda: len(full_node_api.full_node.server.get_connections()) == 1)

    async def register_for_coin_updates(
        self: Self, request: wallet_protocol.RegisterForCoinUpdates, *, test: bool = False
    ) -> Message | None:
        return make_msg(
            ProtocolMessageTypes.respond_to_coin_updates,
            wallet_protocol.RespondToCoinUpdates(
                [], uint32(0), [CoinState(Coin(bytes32.zeros, bytes32.zeros, uint64(0)), uint32(0), uint32(0))]
            ),
        )

    async def validate_received_state_from_peer(*args: Any) -> bool:
        # It's an interesting case here where we don't hit this unless something is broken
        return True  # pragma: no cover

    assert full_node_api.full_node._server is not None
    with patch_request_handler(
        api=full_node_api.full_node._server.get_connections()[0].api, handler=register_for_coin_updates
    ):
        monkeypatch.setattr(
            wallet_node,
            "validate_received_state_from_peer",
            types.MethodType(validate_received_state_from_peer, wallet_node),
        )

        with pytest.raises(PeerRequestException):
            await wallet_node.get_coin_state([], wallet_node.get_full_node_peer())


@pytest.mark.limit_consensus_modes(allowed=[ConsensusMode.HARD_FORK_2_0])
@pytest.mark.anyio
@pytest.mark.standard_block_tools
async def test_start_with_multiple_key_types(
    simulator_and_wallet: OldSimulatorsAndWallets, self_hostname: str, default_400_blocks: list[FullBlock]
) -> None:
    [_full_node_api], [(wallet_node, _wallet_server)], _bt = simulator_and_wallet

    async def restart_with_fingerprint(fingerprint: int | None) -> None:
        wallet_node._close()
        await wallet_node._await_closed(shutting_down=False)
        await wallet_node._start_with_fingerprint(fingerprint=fingerprint)

    initial_sk = wallet_node.wallet_state_manager.private_key

    pk: G1Element = await wallet_node.keychain_proxy.add_key(
        "c00000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000",
        None,
        private=False,
    )
    fingerprint_pk: int = pk.get_fingerprint()

    await restart_with_fingerprint(fingerprint_pk)
    assert wallet_node.wallet_state_manager.private_key is None
    assert wallet_node.wallet_state_manager.root_pubkey == G1Element()

    await wallet_node.keychain_proxy.delete_key_by_fingerprint(fingerprint_pk)

    await restart_with_fingerprint(fingerprint_pk)
    assert wallet_node.wallet_state_manager.private_key == initial_sk


@pytest.mark.limit_consensus_modes(allowed=[ConsensusMode.HARD_FORK_2_0])
@pytest.mark.anyio
@pytest.mark.standard_block_tools
async def test_start_with_multiple_keys(
    simulator_and_wallet: OldSimulatorsAndWallets, self_hostname: str, default_400_blocks: list[FullBlock]
) -> None:
    [_full_node_api], [(wallet_node, _wallet_server)], _bt = simulator_and_wallet

    async def restart_with_fingerprint(fingerprint: int | None) -> None:
        wallet_node._close()
        await wallet_node._await_closed(shutting_down=False)
        await wallet_node._start_with_fingerprint(fingerprint=fingerprint)

    initial_sk = wallet_node.wallet_state_manager.private_key

    sk_2: PrivateKey = await wallet_node.keychain_proxy.add_key(
        (
            "cup smoke miss park baby say island tomorrow segment lava bitter easily settle gift "
            "renew arrive kangaroo dilemma organ skin design salt history awesome"
        ),
        None,
        private=True,
    )
    fingerprint_2: int = sk_2.get_g1().get_fingerprint()

    await restart_with_fingerprint(fingerprint_2)
    assert wallet_node.wallet_state_manager.private_key == sk_2

    await wallet_node.keychain_proxy.delete_key_by_fingerprint(fingerprint_2)

    await restart_with_fingerprint(fingerprint_2)
    assert wallet_node.wallet_state_manager.private_key == initial_sk


class HeaderBlockCase(enum.Enum):
    NoneResponse = 0
    WrongCount = 1
    WrongHeight = 2
    NonTx = 3
    ValidResponse = 4


@pytest.mark.limit_consensus_modes(allowed=[ConsensusMode.HARD_FORK_2_0], reason="irrelevant")
@pytest.mark.parametrize(
    "header_block_case, expected_success, expected_closed",
    [
        (HeaderBlockCase.NoneResponse, False, False),
        (HeaderBlockCase.WrongCount, False, False),
        (HeaderBlockCase.WrongHeight, False, True),
        (HeaderBlockCase.NonTx, False, False),
        (HeaderBlockCase.ValidResponse, True, False),
    ],
)
@pytest.mark.anyio
async def test_request_and_validate_header_block(
    simulator_and_wallet: OldSimulatorsAndWallets,
    self_hostname: str,
    header_block_case: HeaderBlockCase,
    expected_success: bool,
    expected_closed: bool,
) -> None:
    """
    Covers the header block validation cases (`None` response, wrong count,
    wrong height, non transaction header block and finally a valid response)
    for request_and_validate_header_block.
    """
    [full_node_api], [(wallet_node, _)], _ = simulator_and_wallet
    server = full_node_api.full_node.server
    await full_node_api.farm_new_transaction_block(FarmNewBlockProtocol(bytes32.random()))
    peak = full_node_api.full_node.blockchain.get_peak()
    assert peak is not None
    correct_full_block = await full_node_api.full_node.block_store.get_full_block(peak.header_hash)
    assert correct_full_block is not None
    assert correct_full_block.foliage_transaction_block is not None
    correct_block_header = get_block_header(correct_full_block)
    all_blocks = await full_node_api.get_all_full_blocks()
    wrong_full_block = next(b for b in all_blocks if b.height != correct_full_block.height)
    wrong_height_block_header = get_block_header(wrong_full_block)
    no_tx_block_header = correct_block_header.replace(foliage_transaction_block=None)
    wsc, _ = await add_dummy_connection_wsc(server, self_hostname, 42, NodeType.WALLET, wait_for_peer_added=False)
    requested_height = correct_block_header.height
    calls: list[tuple[uint32, uint32]] = []

    async def request_block_headers(self: FullNodeAPI, request: wallet_protocol.RequestBlockHeaders) -> Message | None:
        calls.append((request.start_height, request.end_height))
        if header_block_case == HeaderBlockCase.NoneResponse:
            reject = wallet_protocol.RejectBlockHeaders(request.start_height, request.end_height)
            return make_msg(ProtocolMessageTypes.reject_block_headers, reject)
        headers = []
        if header_block_case == HeaderBlockCase.WrongCount:
            headers = [correct_block_header, wrong_height_block_header]
        elif header_block_case == HeaderBlockCase.WrongHeight:
            headers = [wrong_height_block_header]
        elif header_block_case == HeaderBlockCase.NonTx:
            headers = [no_tx_block_header]
        elif header_block_case == HeaderBlockCase.ValidResponse:
            headers = [correct_block_header]
        else:
            assert False  # pragma: no cover
        response = wallet_protocol.RespondBlockHeaders(request.start_height, request.end_height, headers)
        return make_msg(ProtocolMessageTypes.respond_block_headers, response)

    with patch_request_handler(api=server.api, handler=request_block_headers):
        result = await request_and_validate_header_block(wsc, requested_height, wallet_node.log)

    assert calls == [(requested_height, requested_height)]
    if expected_success:
        assert result == correct_block_header
    else:
        assert result is None
    if expected_closed:
        assert wsc.closed
    else:
        assert not wsc.closed


@pytest.mark.anyio
@pytest.mark.limit_consensus_modes(allowed=[ConsensusMode.HARD_FORK_2_0], reason="irrelevant")
@pytest.mark.parametrize("created_cached_non_tx", [False, True])
@pytest.mark.parametrize("spent_cached_non_tx", [False, True])
async def test_validate_received_state_from_peer_cached_non_tx(
    simulator_and_wallet: OldSimulatorsAndWallets,
    self_hostname: str,
    created_cached_non_tx: bool,
    spent_cached_non_tx: bool,
) -> None:
    """
    Covers the scenarios where `validate_received_state_from_peer` is called
    with the peer request cache returning non transaction header blocks for the
    created and/or spent heights, to make sure the validation fails and the
    peer's connection stays intact.
    """
    [full_node_api], [(wallet_node, _)], _ = simulator_and_wallet
    server = full_node_api.full_node.server
    await full_node_api.farm_new_transaction_block(FarmNewBlockProtocol(bytes32.random()))
    blocks = await full_node_api.get_all_full_blocks()
    tx_blocks = [b for b in blocks if b.is_transaction_block()]
    assert len(tx_blocks) == 2
    created_tx_header = get_block_header(tx_blocks[-2])
    spent_tx_header = get_block_header(tx_blocks[-1])
    # Create non tx variants
    created_non_tx_block_header = created_tx_header.replace(foliage_transaction_block=None)
    spent_non_tx_block_header = spent_tx_header.replace(foliage_transaction_block=None)
    peer_request_cache = PeerRequestCache()
    coin = Coin(bytes32.random(), bytes32.random(), uint64(1))
    coin_state = CoinState(coin, spent_non_tx_block_header.height, created_tx_header.height)
    if created_cached_non_tx:
        peer_request_cache._blocks.put(created_non_tx_block_header.height, created_non_tx_block_header)
        coin_state = CoinState(coin, None, created_non_tx_block_header.height)
    if spent_cached_non_tx:
        peer_request_cache.add_to_blocks(created_tx_header)
        peer_request_cache._blocks.put(spent_non_tx_block_header.height, spent_non_tx_block_header)
    wsc, _ = await add_dummy_connection_wsc(server, self_hostname, 42, NodeType.WALLET, wait_for_peer_added=False)
    result = await wallet_node.validate_received_state_from_peer(
        coin_state=coin_state, peer=wsc, peer_request_cache=peer_request_cache, fork_height=None
    )
    assert result is False
    assert not wsc.closed


@pytest.mark.anyio
@pytest.mark.limit_consensus_modes(allowed=[ConsensusMode.HARD_FORK_2_0], reason="irrelevant")
async def test_collect_valid_states(
    simulator_and_wallet: OldSimulatorsAndWallets,
    self_hostname: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    Covers the scenario where validate_received_state_from_peer raises an
    exception for a coin state to make sure we collect the valid states and log
    the error for the invalid ones.
    """
    [full_node_api], [(wallet_node, _)], _ = simulator_and_wallet
    wsc, _ = await add_dummy_connection_wsc(full_node_api.server, self_hostname, 42, NodeType.WALLET)
    good_coin_state = CoinState(Coin(bytes32.random(), bytes32.random(), uint64(2)), None, uint32(2))
    bad_coin_state = CoinState(Coin(bytes32.random(), bytes32.random(), uint64(1)), None, uint32(1))

    async def validate_received_state_from_peer(
        self: WalletNode,
        coin_state: CoinState,
        peer: WSChiaConnection,
        peer_request_cache: PeerRequestCache,
        fork_height: uint32 | None,
    ) -> bool:
        if coin_state.coin.name() == bad_coin_state.coin.name():
            raise Exception("testing collect_valid_states")
        return True

    monkeypatch.setattr(type(wallet_node), "validate_received_state_from_peer", validate_received_state_from_peer)
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        valid_states = await wallet_node._collect_valid_states(
            inner_states=[bad_coin_state, good_coin_state], peer=wsc, cache=PeerRequestCache(), fork_height=None
        )
    assert [cs.coin.name() for cs in valid_states] == [good_coin_state.coin.name()]
    assert f"Failed to validate coin_state {bad_coin_state}" in caplog.text


@pytest.mark.limit_consensus_modes(allowed=[ConsensusMode.HARD_FORK_2_0])
@pytest.mark.anyio
async def test_state_update_received_rejects_oversized_update(
    simulator_and_wallet: OldSimulatorsAndWallets, self_hostname: str, caplog: pytest.LogCaptureFixture
) -> None:
    [full_node_api], [(wallet_node, wallet_server)], _ = simulator_and_wallet
    await wallet_server.start_client(PeerInfo(self_hostname, full_node_api.server.get_port()), None)
    peer = next(iter(wallet_server.all_connections.values()))

    wallet_node.config["max_coin_state_update_items"] = 2
    coin_generator = CoinGenerator()
    items = [CoinState(coin_generator.get().coin, None, None) for _ in range(10)]
    update = wallet_protocol.CoinStateUpdate(uint32(1), uint32(0), bytes32(b"\0" * 32), items)
    api = WalletNodeAPI(wallet_node)

    with caplog.at_level(logging.ERROR):
        await wallet_node.state_update_received(update, peer)
        assert "coin state update with too many items" in caplog.text
        caplog.clear()

        await api.coin_state_update(bytes(update), peer)
        await time_out_assert(10, lambda: "coin state update with too many items" in caplog.text)


@pytest.mark.limit_consensus_modes(allowed=[ConsensusMode.HARD_FORK_2_0])
@pytest.mark.anyio
async def test_state_update_received_accepts_update_within_limit(
    simulator_and_wallet: OldSimulatorsAndWallets, self_hostname: str, caplog: pytest.LogCaptureFixture
) -> None:
    [full_node_api], [(wallet_node, wallet_server)], _ = simulator_and_wallet
    await wallet_server.start_client(PeerInfo(self_hostname, full_node_api.server.get_port()), None)
    peer = next(iter(wallet_server.all_connections.values()))

    wallet_node.config["max_coin_state_update_items"] = 5
    update = wallet_protocol.CoinStateUpdate(uint32(1), uint32(0), bytes32(b"\0" * 32), [])

    with caplog.at_level(logging.INFO):
        await wallet_node.state_update_received(update, peer)

    assert not peer.closed
    assert peer.peer_info.host not in wallet_server.banned_peers
    assert "Received coin state update" in caplog.text
    assert "0 items" in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize(
    "subscription_kind",
    ["puzzle_hash", "coin_id"],
)
async def test_process_new_subscriptions_continues_after_peer_error(
    setup_two_nodes_and_wallet: OldSimulatorsAndWallets,
    self_hostname: str,
    subscription_kind: str,
) -> None:
    """One failing peer must not skip subscription registration on later peers."""
    [bad_fn_api, good_fn_api], [(wallet_node, wallet_server)], _ = setup_two_nodes_and_wallet
    # Keep both peers; do not prefer a trusted peer that would disconnect the other.
    wallet_node.config["trusted_peers"] = {}

    assert await wallet_server.start_client(PeerInfo(self_hostname, bad_fn_api.server.get_port()), None)
    assert await wallet_server.start_client(PeerInfo(self_hostname, good_fn_api.server.get_port()), None)
    await time_out_assert(10, lambda: len(wallet_server.get_connections(NodeType.FULL_NODE)) == 2)

    target = bytes32.random()

    async def register_for_ph_updates(
        self: object, request: wallet_protocol.RegisterForPhUpdates, peer: WSChiaConnection
    ) -> None:
        raise RuntimeError("simulated peer failure")

    async def register_for_coin_updates(
        self: object, request: wallet_protocol.RegisterForCoinUpdates, peer: WSChiaConnection
    ) -> None:
        raise RuntimeError("simulated peer failure")

    if subscription_kind == "puzzle_hash":
        handler: Any = register_for_ph_updates

        def good_peer_subscribed() -> bool:
            return target in good_fn_api.full_node.subscriptions.puzzle_subscriptions(wallet_server.node_id)

    else:
        handler = register_for_coin_updates

        def good_peer_subscribed() -> bool:
            return target in good_fn_api.full_node.subscriptions.coin_subscriptions(wallet_server.node_id)

    with patch_request_handler(api=bad_fn_api, handler=handler):
        if subscription_kind == "puzzle_hash":
            await wallet_node.new_peak_queue.subscribe_to_puzzle_hashes([target])
        else:
            await wallet_node.new_peak_queue.subscribe_to_coin_ids([target])
        await time_out_assert(10, good_peer_subscribed)
        await time_out_assert(10, lambda: bad_fn_api.server.node_id not in wallet_server.all_connections)

    assert good_fn_api.server.node_id in wallet_server.all_connections
