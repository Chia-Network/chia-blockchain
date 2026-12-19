from __future__ import annotations

from chia_rs import CoinSpend
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint64
from clvm.CLVMObject import CLVMStorage

from chia.types.blockchain_format.coin import Coin
from chia.types.blockchain_format.program import INFINITE_COST, Program, run_with_cost
from chia.types.condition_opcodes import ConditionOpcode
from chia.wallet.wallet_spend_bundle import WalletSpendBundle

# Puzzle output is walked node by node and never expanded into a tree: CLVM shares subtrees, so a cheap output can be
# a DAG whose tree form is exponentially large. Reading an atom copies it, and a cheap list can reference one large
# atom many times, so the memos kept per spend are capped. Each memo costs its length plus one; a memo list that would
# exceed the cap is treated as malformed. Memos stored literally in a block generator always fit.
MAX_MEMO_BYTES_PER_SPEND = 1_000_000


def _create_coin_args(condition: Program) -> tuple[Program, Program, CLVMStorage] | None:
    """
    Return (puzzle_hash, amount, memos) if `condition` is a nil-terminated CREATE_COIN with at least three arguments.
    """
    pair = condition.pair
    if pair is None or pair[0].atom != ConditionOpcode.CREATE_COIN:
        return None
    args: list[CLVMStorage] = []
    node = pair[1]
    while (pair := node.pair) is not None:
        if len(args) < 3:
            args.append(pair[0])
        node = pair[1]
    if len(args) < 3 or node.atom != b"":
        return None
    return Program(args[0]), Program(args[1]), args[2]


def _memo_atoms(memos: CLVMStorage, budget: int) -> list[bytes] | None:
    """
    Return the atoms of `memos` if it is a non-empty nil-terminated list whose atoms fit in `budget`. Nested items are
    skipped without being expanded.
    """
    atoms: list[bytes] = []
    node = memos
    while (pair := node.pair) is not None:
        atom = pair[0].atom
        if atom is not None:
            budget -= len(atom) + 1
            if budget < 0:
                return None
            atoms.append(atom)
        node = pair[1]
    if node is memos or node.atom != b"":
        return None
    return atoms


def compute_memos_for_spend(coin_spend: CoinSpend) -> dict[bytes32, list[bytes]]:
    _, result = run_with_cost(coin_spend.puzzle_reveal, INFINITE_COST, coin_spend.solution)
    memos: dict[bytes32, list[bytes]] = {}
    budget = MAX_MEMO_BYTES_PER_SPEND
    for condition in result.as_iter():
        args = _create_coin_args(condition)
        if args is None:
            continue
        puzzle_hash, amount, memo_list = args
        coin_added = Coin(coin_spend.coin.name(), bytes32(puzzle_hash.as_atom()), uint64(amount.as_int()))
        coin_memos = _memo_atoms(memo_list, budget)
        if coin_memos is None:
            # If it's not a list, it's not the correct format
            continue
        budget -= sum(len(memo) + 1 for memo in coin_memos)
        memos[coin_added.name()] = coin_memos
    return memos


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
