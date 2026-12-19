from __future__ import annotations

from typing import Any

import pytest
from chia_rs import CoinSpend, G2Element
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint64

from chia.types.blockchain_format.coin import Coin
from chia.types.blockchain_format.program import INFINITE_COST, Program, run_with_cost
from chia.types.coin_spend import make_spend
from chia.util.casts import int_from_bytes
from chia.wallet.util.compute_memos import MAX_MEMO_BYTES_PER_SPEND, compute_memos, compute_memos_for_spend
from chia.wallet.wallet_spend_bundle import WalletSpendBundle

PARENT = Coin(bytes32.zeros, bytes32.zeros, uint64(1))
PH = bytes32(b"\x11" * 32)
HINT = bytes32(b"\x22" * 32)

# Spend 0 of testnet11 block 5119948: its CREATE_COIN memo is (hint . X24), where X(n) = (X(n-1) . X(n-1)), a binary
# DAG of 24 shared levels that expands to 16,777,215 pairs.
TESTNET11_5119948_SPEND_0 = CoinSpend.from_bytes(
    bytes.fromhex(
        "b334d828d0ff59fba10fdf8813071ed2997a3338d59858fda5b52b37cebc4b4113dfbbf107837b70fec85fb0d7eae4d8e0269cde"
        "99df8dcb3091634d6e71b5a60000000000000001ff04ffff04ffff0133ffff04ffff01a003c8adaf87e5af0e4087c9b5271feff4"
        "d17f33b68fba84bf1c0846f4e649abeeffff04ffff0101ffff04ffff04ffff01a01be28015a17f791612ed6b960fb0c6bb96fdd6"
        "4e722119c30a609280362bd18bffff02ffff01ff04ff01ff0180ffff02ffff01ff04ff01ff0180ffff02ffff01ff04ff01ff0180"
        "ffff02ffff01ff04ff01ff0180ffff02ffff01ff04ff01ff0180ffff02ffff01ff04ff01ff0180ffff02ffff01ff04ff01ff0180"
        "ffff02ffff01ff04ff01ff0180ffff02ffff01ff04ff01ff0180ffff02ffff01ff04ff01ff0180ffff02ffff01ff04ff01ff0180"
        "ffff02ffff01ff04ff01ff0180ffff02ffff01ff04ff01ff0180ffff02ffff01ff04ff01ff0180ffff02ffff01ff04ff01ff0180"
        "ffff02ffff01ff04ff01ff0180ffff02ffff01ff04ff01ff0180ffff02ffff01ff04ff01ff0180ffff02ffff01ff04ff01ff0180"
        "ffff02ffff01ff04ff01ff0180ffff02ffff01ff04ff01ff0180ffff02ffff01ff04ff01ff0180ffff02ffff01ff04ff01ff0180"
        "ffff02ffff01ff04ff01ff0180ffff012a80808080808080808080808080808080808080808080808080ff8080808080ff808080"
    )
)


def child(puzzle_hash: bytes32 = PH, amount: int = 1) -> bytes32:
    return Coin(PARENT.name(), puzzle_hash, uint64(amount)).name()


def spend_returning(conditions: Any) -> CoinSpend:
    return make_spend(PARENT, Program.to(1), Program.to(conditions))


def legacy_compute_memos_for_spend(coin_spend: CoinSpend) -> dict[bytes32, list[bytes]]:
    """The previous implementation, which expands the whole output with `as_python()`."""
    _, result = run_with_cost(coin_spend.puzzle_reveal, INFINITE_COST, coin_spend.solution)
    memos: dict[bytes32, list[bytes]] = {}
    for condition in result.as_python():
        if condition[0] == b"\x33" and len(condition) >= 4:
            coin_added = Coin(coin_spend.coin.name(), bytes32(condition[1]), uint64(int_from_bytes(condition[2])))
            if type(condition[3]) is not list:
                continue
            memos[coin_added.name()] = [mem for mem in condition[3] if isinstance(mem, bytes)]
    return memos


def quote(value: Any) -> Program:
    return Program.to((1, value))


def make_list(*items: Program) -> Program:
    """An expression evaluating to the list of the values of `items`."""
    expression = quote(None)
    for item in reversed(items):
        expression = Program.to([4, item, expression])
    return expression


def dag(depth: int) -> Program:
    """An expression evaluating to X(depth), where X(0) = 42 and X(n) = (X(n-1) . X(n-1)): 2**depth leaves as a tree."""
    expression = quote(42)
    for _ in range(depth):
        expression = Program.to([2, quote([4, 1, 1]), expression])
    return expression


def spend_computing(*conditions: Program) -> CoinSpend:
    return make_spend(PARENT, make_list(*conditions), Program.to(None))


def create_coin(memos: Program, *extra_args: Program) -> Program:
    return make_list(quote(51), quote(PH), quote(1), memos, *extra_args)


@pytest.mark.parametrize(
    "conditions, expected",
    [
        ([[51, PH, 1, [HINT]]], {child(): [HINT]}),
        ([[51, PH, 1, [HINT, b"note", b""]]], {child(): [HINT, b"note", b""]}),
        ([[51, PH, 1]], {}),
        ([[51, PH, 1, []]], {}),
        ([[51, PH, 1, HINT]], {}),
        ([[51, PH, 1, (HINT, b"tail")]], {}),
        ([[51, PH, 1, [HINT, [b"a", b"b"], b"c"]]], {child(): [HINT, b"c"]}),
        ([[51, PH, 1, [[HINT]]]], {child(): []}),
        ([[51, PH, 1, [HINT], b"extra", [1, 2]]], {child(): [HINT]}),
        ([(51, (PH, (1, ([HINT], b"tail"))))], {}),
        ([[b"\x00\x33", PH, 1, [HINT]]], {}),
        ([[1, b"remark", [HINT]], [60, b"msg"], [51, PH, 1, [HINT]]], {child(): [HINT]}),
        ([[51, PH, 1, [HINT]], [51, PH, 2, [b"two"]]], {child(): [HINT], child(amount=2): [b"two"]}),
        ([[51, PH, 1, [b"a"]], [51, PH, 1, [b"b"]]], {child(): [b"b"]}),
        ([[51, PH, 1, [HINT] * 100]], {child(): [HINT] * 100}),
        ([], {}),
    ],
)
def test_matches_legacy(conditions: Any, expected: dict[bytes32, list[bytes]]) -> None:
    coin_spend = spend_returning(conditions)
    assert compute_memos_for_spend(coin_spend) == expected
    assert legacy_compute_memos_for_spend(coin_spend) == expected


@pytest.mark.parametrize("conditions", [[[51, b"short", 1, [HINT]]], [[51, PH, -1, [HINT]]], [[51, [PH], 1, [HINT]]]])
def test_invalid_create_coin_raises(conditions: Any) -> None:
    coin_spend = spend_returning(conditions)
    with pytest.raises((ValueError, TypeError)):
        legacy_compute_memos_for_spend(coin_spend)
    with pytest.raises(ValueError):
        compute_memos_for_spend(coin_spend)


def test_compute_memos_concatenates_across_spends() -> None:
    bundle = WalletSpendBundle(
        [spend_returning([[51, PH, 1, [b"a"]]]), spend_returning([[51, PH, 1, [b"b"]]])], G2Element()
    )
    assert compute_memos(bundle) == {child(): [b"a", b"b"]}


def test_testnet11_block_5119948() -> None:
    assert compute_memos_for_spend(TESTNET11_5119948_SPEND_0) == {}


@pytest.mark.parametrize("depth", [24, 28, 32])
def test_shared_dag_is_not_expanded(depth: int) -> None:
    hint_then_dag = create_coin(make_list(quote(HINT), dag(depth)))
    assert compute_memos_for_spend(spend_computing(hint_then_dag)) == {child(): [HINT]}
    for memos in [dag(depth), Program.to([4, quote(HINT), dag(depth)])]:
        assert compute_memos_for_spend(spend_computing(create_coin(memos))) == {}
    remark = make_list(quote(1), dag(depth))
    trailing = create_coin(quote([HINT]), dag(depth))
    assert compute_memos_for_spend(spend_computing(remark, trailing)) == {child(): [HINT]}
    with pytest.raises(ValueError):
        compute_memos_for_spend(spend_computing(make_list(quote(51), dag(depth), quote(1), quote([HINT]))))


def test_shared_atom_memos_are_capped() -> None:
    atom = b"\xab" * (MAX_MEMO_BYTES_PER_SPEND // 10)

    def spend_with_coins(*copies: int) -> CoinSpend:
        # `1` evaluates to the solution, so every memo references the same atom node
        coins = [
            make_list(quote(51), quote(PH), quote(i), make_list(*[Program.to(1)] * n)) for i, n in enumerate(copies)
        ]
        return make_spend(PARENT, make_list(*coins), Program.to(atom))

    assert compute_memos_for_spend(spend_with_coins(9)) == {child(amount=0): [atom] * 9}
    assert compute_memos_for_spend(spend_with_coins(10)) == {}
    assert compute_memos_for_spend(spend_with_coins(5, 5, 4)) == {
        child(amount=0): [atom] * 5,
        child(amount=2): [atom] * 4,
    }
