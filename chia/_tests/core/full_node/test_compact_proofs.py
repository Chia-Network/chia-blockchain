from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import cast

import pytest
from chia_rs import FullBlock
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint8, uint32

from chia._tests.util.time_out_assert import time_out_assert
from chia.consensus.block_body_validation import ForkInfo
from chia.full_node.block_store import BlockStore
from chia.protocols import full_node_protocol, timelord_protocol
from chia.protocols.outbound_message import Message
from chia.protocols.protocol_message_types import ProtocolMessageTypes
from chia.server.server import ChiaServer
from chia.server.ws_connection import WSChiaConnection
from chia.simulator.block_tools import BlockTools
from chia.simulator.full_node_simulator import FullNodeSimulator
from chia.simulator.vdf_prover import get_vdf_info_and_proof
from chia.types.blockchain_format.classgroup import ClassgroupElement
from chia.types.blockchain_format.vdf import CompressibleVDFField, VDFInfo
from chia.util.task_referencer import create_referenced_task

OneNode = tuple[FullNodeSimulator, ChiaServer, BlockTools]


def compact_proof(
    bt: BlockTools, block: FullBlock, vdf: VDFInfo, field: CompressibleVDFField
) -> timelord_protocol.RespondCompactProofOfTime:
    info, proof = get_vdf_info_and_proof(
        bt.constants, ClassgroupElement.get_default_element(), vdf.challenge, vdf.number_of_iterations, True
    )
    return timelord_protocol.RespondCompactProofOfTime(info, proof, block.header_hash, block.height, uint8(field))


def ip_proof(bt: BlockTools, block: FullBlock) -> timelord_protocol.RespondCompactProofOfTime:
    return compact_proof(bt, block, block.reward_chain_block.challenge_chain_ip_vdf, CompressibleVDFField.CC_IP_VDF)


async def add_chain(node: FullNodeSimulator, bt: BlockTools) -> list[FullBlock]:
    peak = await node.full_node.blockchain.get_full_peak()
    assert peak is not None
    blocks = bt.get_consecutive_blocks(10, block_list_input=[peak], skip_slots=1)
    for block in blocks[1:]:
        await node.full_node.add_block(block)
    return blocks


async def stored(node: FullNodeSimulator, header_hash: bytes32) -> FullBlock:
    store = cast(BlockStore, node.full_node.block_store)
    store.rollback_cache_block(header_hash)
    block = await store.get_full_block(header_hash)
    assert block is not None
    return block


@pytest.mark.limit_consensus_modes(reason="save time")
@pytest.mark.anyio
async def test_new_compact_vdf_does_not_wait_for_writer(one_node_one_block: OneNode) -> None:
    node, _, bt = one_node_one_block
    full_node = node.full_node
    blocks = await add_chain(node, bt)
    request = full_node_protocol.NewCompactVDF(
        uint32(1),
        bytes32.zeros,
        uint8(CompressibleVDFField.CC_IP_VDF),
        blocks[1].reward_chain_block.challenge_chain_ip_vdf,
    )
    held = asyncio.Event()
    finish = asyncio.Event()

    async def hold_writer() -> None:
        async with full_node.block_store.transaction():
            held.set()
            await finish.wait()

    task = create_referenced_task(hold_writer())
    try:
        await held.wait()
        # an unknown block returns before the peer is used
        await asyncio.wait_for(full_node.new_compact_vdf(request, cast(WSChiaConnection, None)), timeout=10)
        assert not task.done()
    finally:
        finish.set()
        await task


@pytest.mark.limit_consensus_modes(reason="save time")
@pytest.mark.anyio
async def test_concurrent_duplicate_proofs_write_once(
    one_node_one_block: OneNode, monkeypatch: pytest.MonkeyPatch
) -> None:
    node, _, bt = one_node_one_block
    full_node = node.full_node
    block = (await add_chain(node, bt))[1]
    proof = ip_proof(bt, block)
    accepted = 0
    both_accepted = asyncio.Event()
    writes = 0
    can_accept = full_node._can_accept_compact_proof
    replace_proof = full_node.block_store.replace_proof

    async def counting_can_accept(*args: object) -> bool:
        nonlocal accepted
        ret = await can_accept(*args)  # type: ignore[arg-type]
        accepted += ret
        if accepted == 2:
            both_accepted.set()
        return ret

    async def counting_replace(header_hash: bytes32, new_block: FullBlock) -> None:
        nonlocal writes
        writes += 1
        await replace_proof(header_hash, new_block)

    monkeypatch.setattr(full_node, "_can_accept_compact_proof", counting_can_accept)
    monkeypatch.setattr(full_node.block_store, "replace_proof", counting_replace)

    # both pass the check before either one replaces the proof
    async with full_node.blockchain.compact_proof_lock:
        tasks = [create_referenced_task(full_node.add_compact_proof_of_time(proof)) for _ in range(2)]
        await asyncio.wait_for(both_accepted.wait(), timeout=10)
    await asyncio.gather(*tasks)
    assert writes == 1
    assert (await stored(node, block.header_hash)).challenge_chain_ip_proof == proof.vdf_proof


@pytest.mark.limit_consensus_modes(reason="save time")
@pytest.mark.anyio
async def test_stale_cache_does_not_undo_replaced_proof(one_node_one_block: OneNode) -> None:
    node, _, bt = one_node_one_block
    full_node = node.full_node
    block = (await add_chain(node, bt))[1]
    assert len(block.finished_sub_slots) > 0
    first = ip_proof(bt, block)
    slot_vdf = block.finished_sub_slots[0].challenge_chain.challenge_chain_end_of_slot_vdf
    second = compact_proof(bt, block, slot_vdf, CompressibleVDFField.CC_EOS_VDF)

    await full_node.add_compact_proof_of_time(first)
    # a get_full_block() that read the DB before the first replacement
    cast(BlockStore, full_node.block_store).block_cache.put(block.header_hash, block)
    await full_node.add_compact_proof_of_time(second)

    result = await stored(node, block.header_hash)
    assert result.challenge_chain_ip_proof == first.vdf_proof
    assert result.finished_sub_slots[0].proofs.challenge_chain_slot_proof == second.vdf_proof


@pytest.mark.limit_consensus_modes(reason="save time")
@pytest.mark.anyio
async def test_proof_replaced_while_block_reorged_out(
    one_node_one_block: OneNode, monkeypatch: pytest.MonkeyPatch
) -> None:
    node, _, bt = one_node_one_block
    full_node = node.full_node
    blocks = await add_chain(node, bt)
    block = blocks[1]
    proof = ip_proof(bt, block)
    accepted = asyncio.Event()
    can_accept = full_node._can_accept_compact_proof

    async def signalling_can_accept(*args: object) -> bool:
        ret = await can_accept(*args)  # type: ignore[arg-type]
        accepted.set()
        return ret

    monkeypatch.setattr(full_node, "_can_accept_compact_proof", signalling_can_accept)
    fork = bt.get_consecutive_blocks(12, block_list_input=blocks[:1], seed=b"fork")
    async with full_node.blockchain.compact_proof_lock:
        task = create_referenced_task(full_node.add_compact_proof_of_time(proof))
        await asyncio.wait_for(accepted.wait(), timeout=10)
        fork_info = ForkInfo(blocks[0].height, blocks[0].height, blocks[0].header_hash)
        for b in fork[1:]:
            await full_node.add_block(b, fork_info=fork_info)
        assert full_node.blockchain.height_to_hash(block.height) == fork[1].header_hash
    await task
    # the proof is still valid for the orphaned block, and the chain is untouched
    assert (await stored(node, block.header_hash)).challenge_chain_ip_proof == proof.vdf_proof
    peak = full_node.blockchain.get_peak()
    assert peak is not None and peak.header_hash == fork[-1].header_hash
    records = await full_node.block_store.get_block_records_in_range(block.height, block.height)
    assert set(records) == {fork[1].header_hash}

    # a later proof for the orphaned block is rejected
    monkeypatch.undo()
    assert not await full_node._can_accept_compact_proof(
        proof.vdf_info, proof.vdf_proof, proof.height, proof.header_hash, CompressibleVDFField.CC_IP_VDF
    )


@pytest.mark.limit_consensus_modes(reason="save time")
@pytest.mark.anyio
@pytest.mark.parametrize("gossip_first", [True, False])
async def test_duplicate_proof_from_timelord_and_peer(
    one_node_one_block: OneNode, monkeypatch: pytest.MonkeyPatch, gossip_first: bool
) -> None:
    node, server, bt = one_node_one_block
    full_node = node.full_node
    block = (await add_chain(node, bt))[1]
    proof = ip_proof(bt, block)
    response = full_node_protocol.RespondCompactVDF(
        proof.height, proof.header_hash, proof.field_vdf, proof.vdf_info, proof.vdf_proof
    )
    peer = cast(WSChiaConnection, SimpleNamespace(peer_node_id=bytes32.zeros))
    accepted = 0
    writes = 0
    broadcasts = 0
    can_accept = full_node._can_accept_compact_proof
    replace_proof = full_node.block_store.replace_proof

    async def counting_can_accept(*args: object) -> bool:
        nonlocal accepted
        ret = await can_accept(*args)  # type: ignore[arg-type]
        accepted += ret
        return ret

    async def counting_replace(header_hash: bytes32, new_block: FullBlock) -> None:
        nonlocal writes
        writes += 1
        await replace_proof(header_hash, new_block)

    async def counting_send(messages: list[Message], *args: object) -> None:
        nonlocal broadcasts
        broadcasts += sum(m.type == ProtocolMessageTypes.new_compact_vdf.value for m in messages)

    monkeypatch.setattr(full_node, "_can_accept_compact_proof", counting_can_accept)
    monkeypatch.setattr(full_node.block_store, "replace_proof", counting_replace)
    monkeypatch.setattr(server, "send_to_all", counting_send)

    handlers = [full_node.add_compact_vdf(response, peer), full_node.add_compact_proof_of_time(proof)]
    if not gossip_first:
        handlers.reverse()
    async with full_node.blockchain.compact_proof_lock:
        tasks = []
        for count, handler in enumerate(handlers, start=1):
            tasks.append(create_referenced_task(handler))
            await time_out_assert(10, lambda: accepted, count)
        await asyncio.sleep(0.1)
        assert writes == 0
    await asyncio.gather(*tasks)
    assert (writes, broadcasts) == (1, 1)
