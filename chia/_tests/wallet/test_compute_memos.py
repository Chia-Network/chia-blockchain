from __future__ import annotations

import dataclasses
from typing import Any, cast

import pytest
from chia_rs import CoinSpend, G2Element
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint64
from clvm.CLVMObject import CLVMStorage

from chia.types.blockchain_format.coin import Coin
from chia.types.blockchain_format.program import INFINITE_COST, Program, run_with_cost
from chia.types.blockchain_format.serialized_program import SerializedProgram
from chia.types.coin_spend import make_spend
from chia.wallet.db_wallet.db_wallet_puzzles import MIRROR_PUZZLE_HASH, get_mirror_info
from chia.wallet.util.compute_memos import (
    MAX_MEMO_BYTES_PER_SPEND,
    compute_memos,
    compute_memos_for_spend,
    create_coin_memos,
)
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


def quote(value: Any) -> Program:
    return Program.to((1, value))


def make_list(*items: Program, tail: Program = quote(None)) -> Program:
    """An expression evaluating to the list of the values of `items`, terminated by the value of `tail`."""
    expression = tail
    for item in reversed(items):
        expression = Program.to([4, item, expression])
    return expression


def dag(depth: int) -> Program:
    """An expression evaluating to X(depth), where X(0) = 42 and X(n) = (X(n-1) . X(n-1)): 2**depth leaves as a tree."""
    expression = quote(42)
    for _ in range(depth):
        expression = Program.to([2, quote([4, 1, 1]), expression])
    return expression


def shared(value: Program, body: Program) -> Program:
    """An expression evaluating `body` with `2` bound to the value of `value`, so every `2` is the same node."""
    return Program.to([2, quote(body), make_list(value)])


# With env (REPEAT count list item): (if count (REPEAT (- count 1) (c item list) item) list)
REPEAT = Program.to(
    [2, [3, 5, quote([2, 2, [4, 2, [4, [17, 5, quote(1)], [4, [4, 23, 11], [4, 23, quote(None)]]]]]), quote(11)], 1]
)


def repeat(count: int, item: Program, tail: Program = quote(None)) -> Program:
    """An expression evaluating to `count` references to the value of `item`, terminated by the value of `tail`."""
    return Program.to([2, quote(REPEAT), make_list(quote(REPEAT), quote(count), tail, item)])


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
        ([(51, (PH, (1, ([HINT], b"tail"))))], {child(): [HINT]}),
        ([[b"\x00\x33", PH, 1, [HINT]]], {}),
        ([[1, b"remark", [HINT]], [60, b"msg"], [51, PH, 1, [HINT]]], {child(): [HINT]}),
        ([[51, PH, 1, [HINT]], [51, PH, 2, [b"two"]]], {child(): [HINT], child(amount=2): [b"two"]}),
        ([[51, PH, 1, [b"a"]], [51, PH, 1, [b"b"]]], {child(): [b"b"]}),
        ([[51, PH, 1, [HINT] * 100]], {child(): [HINT] * 100}),
        ([], {}),
    ],
)
def test_compute_memos_for_spend(conditions: Any, expected: dict[bytes32, list[bytes]]) -> None:
    assert compute_memos_for_spend(spend_returning(conditions)) == expected


@pytest.mark.parametrize("conditions", [[[51, b"short", 1, [HINT]]], [[51, PH, -1, [HINT]]], [[51, [PH], 1, [HINT]]]])
def test_invalid_create_coin_raises(conditions: Any) -> None:
    with pytest.raises(ValueError):
        compute_memos_for_spend(spend_returning(conditions))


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


def test_spent_budget_keeps_earlier_coins() -> None:
    atom = b"\xab" * (MAX_MEMO_BYTES_PER_SPEND // 10)

    def spend_with_coins(*copies: int) -> CoinSpend:
        # `1` evaluates to the solution, so every memo references the same atom node
        coins = [
            make_list(quote(51), quote(PH), quote(i), make_list(*[Program.to(1)] * n)) for i, n in enumerate(copies)
        ]
        return make_spend(PARENT, make_list(*coins), Program.to(atom))

    assert compute_memos_for_spend(spend_with_coins(9)) == {child(amount=0): [atom] * 9}
    assert compute_memos_for_spend(spend_with_coins(10)) == {}
    assert compute_memos_for_spend(spend_with_coins(5, 5, 4)) == {child(amount=0): [atom] * 5}


@pytest.mark.parametrize("item, memos", [(quote(None), [b""] * 10), (quote([HINT]), [])])
def test_every_memo_read_is_charged(monkeypatch: pytest.MonkeyPatch, item: Program, memos: list[bytes]) -> None:
    # each coin costs 2 for its opcode and 1 per memo, so the third coin runs out at its fifth memo
    monkeypatch.setattr("chia.wallet.util.compute_memos.MAX_MEMO_BYTES_PER_SPEND", 30)
    coins = [make_list(quote(51), quote(PH), quote(i), Program.to(2)) for i in range(4)]
    coin_spend = make_spend(PARENT, shared(repeat(10, item), make_list(*coins)), Program.to(None))
    assert compute_memos_for_spend(coin_spend) == {child(amount=0): memos, child(amount=1): memos}


@dataclasses.dataclass(frozen=True)
class CountingNode:
    """A view of `node` that adds one to `reads[0]` per node read, plus the length of every atom copied."""

    node: CLVMStorage
    reads: list[int]

    @property
    def atom(self) -> bytes | None:
        atom = self.node.atom
        self.reads[0] += 1 if atom is None else len(atom) + 1
        return atom

    @property
    def pair(self) -> tuple[CountingNode, CountingNode] | None:
        self.reads[0] += 1
        pair = self.node.pair
        return None if pair is None else (CountingNode(pair[0], self.reads), CountingNode(pair[1], self.reads))


def create_coins(count: int, memos: Program) -> Program:
    return make_list(*[make_list(quote(51), quote(PH), quote(i), memos) for i in range(count)])


@pytest.mark.parametrize(
    "output",
    [
        pytest.param(shared(repeat(10_000, quote(None)), create_coins(400, Program.to(2))), id="nil-memos"),
        pytest.param(shared(repeat(10_000, quote([HINT])), create_coins(40, Program.to(2))), id="pair-memos"),
        pytest.param(
            shared(
                repeat(10_000, quote(None)),
                make_list(
                    *[make_list(quote(51), quote(PH), quote(i), quote([HINT]), tail=Program.to(2)) for i in range(40)]
                ),
            ),
            id="trailing-args",
        ),
        pytest.param(
            repeat(10_000, make_list(quote(b"\xab" * 100), quote(1)), tail=create_coins(1, quote([HINT]))),
            id="opcode-atom",
        ),
        pytest.param(
            shared(quote(b"\xab" * 1_000), create_coins(40, make_list(quote(HINT), tail=Program.to(2)))),
            id="memo-terminator",
        ),
    ],
)
def test_reads_are_bounded_by_budget(monkeypatch: pytest.MonkeyPatch, output: Program) -> None:
    budget = 1_000
    monkeypatch.setattr("chia.wallet.util.compute_memos.MAX_MEMO_BYTES_PER_SPEND", budget)
    _, result = run_with_cost(output, INFINITE_COST, Program.to(None))
    reads = [0]
    for _ in create_coin_memos(cast(CLVMStorage, CountingNode(result, reads))):
        pass
    assert reads[0] < 10 * budget


def mirror_puzzle(memos: Program) -> Program:
    """A puzzle creating an ordinary coin, then a mirror coin with `memos`."""
    return make_list(create_coin(quote([HINT])), make_list(quote(51), quote(MIRROR_PUZZLE_HASH), quote(1), memos))


def test_get_mirror_info() -> None:
    puzzle, solution = mirror_puzzle(quote([HINT, b"https://a", b"https://b"])), Program.to(None)
    expected = (HINT, [b"https://a", b"https://b"])
    assert get_mirror_info(puzzle, solution) == expected
    assert (
        get_mirror_info(SerializedProgram.from_bytes(bytes(puzzle)), SerializedProgram.from_bytes(bytes(solution)))
        == expected
    )
    with pytest.raises(ValueError, match="do not create a mirror coin"):
        get_mirror_info(make_list(create_coin(quote([HINT]))), solution)


def test_get_mirror_info_does_not_expand_shared_dag() -> None:
    puzzle = mirror_puzzle(make_list(quote(HINT), quote(b"https://a"), dag(30)))
    assert get_mirror_info(puzzle, Program.to(None)) == (HINT, [b"https://a"])


@pytest.mark.parametrize("depth", [24, 30])
def test_get_mirror_info_skips_earlier_coin_memos(depth: int) -> None:
    # the earlier coin's memos (a shared DAG, then more than the budget in hints) must not be read to find the mirror
    hints = repeat(MAX_MEMO_BYTES_PER_SPEND // len(HINT), quote(HINT))
    big = make_list(quote(51), quote(PH), quote(1), make_list(quote(HINT), dag(depth), tail=hints))
    mirror = make_list(quote(51), quote(MIRROR_PUZZLE_HASH), quote(1), quote([HINT, b"https://a"]))
    _, result = run_with_cost(make_list(big, mirror), INFINITE_COST, Program.to(None))
    assert [ph for ph, _, _ in create_coin_memos(result)] == []
    assert list(create_coin_memos(result, puzzle_hash_filter=MIRROR_PUZZLE_HASH)) == [
        (MIRROR_PUZZLE_HASH, uint64(1), [HINT, b"https://a"])
    ]
    assert list(create_coin_memos(result, puzzle_hash_filter=HINT)) == []
    assert get_mirror_info(make_list(big, mirror), Program.to(None)) == (HINT, [b"https://a"])
