from __future__ import annotations

from collections.abc import Iterator
from itertools import islice

from chia_rs import CoinSpend
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint64
from clvm.CLVMObject import CLVMStorage

from chia.types.blockchain_format.coin import Coin
from chia.types.blockchain_format.program import INFINITE_COST, Program, run_with_cost
from chia.types.condition_opcodes import ConditionOpcode
from chia.wallet.wallet_spend_bundle import WalletSpendBundle

# Puzzle output is walked node by node and never expanded into a tree: CLVM shares subtrees, so a cheap output can be
# a DAG whose tree form is exponentially large. Shared nodes can still be visited, and their atoms copied, many times,
# so each spend has a read budget: every condition opcode and every memo item costs one, plus its length if it is an
# atom, and a memo list terminator costs its length. Once the budget is spent, only the CREATE_COINs already read are
# returned. Outputs quoted literally in a block generator always fit: each unit charged has a serialized byte behind it.
MAX_MEMO_BYTES_PER_SPEND = 1_000_000


def _items(node: CLVMStorage) -> Iterator[CLVMStorage]:
    while (pair := node.pair) is not None:
        yield pair[0]
        node = pair[1]


def create_coin_memos(
    conditions: CLVMStorage, puzzle_hash_filter: bytes32 | None = None
) -> Iterator[tuple[bytes32, uint64, list[bytes]]]:
    """
    Yield (puzzle_hash, amount, memos) for each CREATE_COIN in `conditions` whose memos are a non-empty nil-terminated
    list. Nested memos are skipped. Arguments after the memos are ignored, as consensus ignores them. If
    `puzzle_hash_filter` is given, other CREATE_COINs are skipped before their memos are read or charged.
    """
    budget = MAX_MEMO_BYTES_PER_SPEND
    for condition in _items(conditions):
        args = list(islice(_items(condition), 4))
        opcode = args[0].atom if args else None
        budget -= 1 if opcode is None else len(opcode) + 1
        if budget < 0:
            return
        if opcode != ConditionOpcode.CREATE_COIN or len(args) < 4:
            continue
        puzzle_hash = bytes32(Program(args[1]).as_atom())
        if puzzle_hash_filter is not None and puzzle_hash != puzzle_hash_filter:
            continue
        amount = uint64(Program(args[2]).as_int())
        if args[3].pair is None:
            continue
        memos: list[bytes] = []
        node = args[3]
        while (pair := node.pair) is not None:
            atom = pair[0].atom
            budget -= 1 if atom is None else len(atom) + 1
            if budget < 0:
                return
            if atom is not None:
                memos.append(atom)
            node = pair[1]
        # only a nil terminator is yielded, and it costs nothing, so an overspent budget is caught by the next charge
        terminator = Program(node).as_atom()
        budget -= len(terminator)
        if terminator == b"":
            yield puzzle_hash, amount, memos


def compute_memos_for_spend(coin_spend: CoinSpend) -> dict[bytes32, list[bytes]]:
    _, result = run_with_cost(coin_spend.puzzle_reveal, INFINITE_COST, coin_spend.solution)
    parent_id = coin_spend.coin.name()
    return {
        Coin(parent_id, puzzle_hash, amount).name(): memos for puzzle_hash, amount, memos in create_coin_memos(result)
    }


def compute_memos(bundle: WalletSpendBundle) -> dict[bytes32, list[bytes]]:
    """
    Retrieves the memos for additions in this spend_bundle, which are formatted as a list in the 3rd parameter of
    CREATE_COIN. If there are no memos, the addition coin_id is not included. If they are not formatted as a list
    of bytes, they are not included. This is expensive to call, it should not be used in full node code.
    """
    memos: dict[bytes32, list[bytes]] = {}
    for coin_spend in bundle.coin_spends:
        spend_memos = compute_memos_for_spend(coin_spend)
        for coin_name, coin_memos in spend_memos.items():
            existing_memos = memos.get(coin_name)
            if existing_memos is None:
                memos[coin_name] = coin_memos
            else:
                memos[coin_name] = existing_memos + coin_memos
    return memos
