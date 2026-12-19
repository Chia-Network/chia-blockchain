from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from chia_rs import CoinSpend, run_chia_program
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint32, uint64
from chialisp import compile as compile_chialisp
from clvm.CLVMObject import CLVMStorage

import chia.data_layer.data_layer_wallet as dl_wallet
from chia.data_layer.data_layer_wallet import (
    DataLayerWallet,
    _find_singleton_create_coin,
    _SingletonRemovedResult,
)
from chia.data_layer.singleton_record import SingletonRecord
from chia.types.blockchain_format.coin import Coin
from chia.types.blockchain_format.program import Program
from chia.types.coin_spend import make_spend
from chia.types.condition_opcodes import ConditionOpcode

CREATE_COIN = bytes(ConditionOpcode.CREATE_COIN)
LAUNCHER_ID = bytes32(b"\x01" * 32)
PARENT_NAME = bytes32(b"\x11" * 32)
HINT = bytes32(b"\xaa" * 32)
ROOT = bytes32(b"\xbb" * 32)
INNER = bytes32(b"\xcc" * 32)
OTHER_PH = bytes32(b"\xdd" * 32)
FULL_PH = bytes32(b"\xee" * 32)


class _FakeWallet:
    def __init__(self) -> None:
        self.log = MagicMock()
        self.add_singleton_record = AsyncMock()
        self._add_subscriptions = AsyncMock()
        self.wallet_state_manager = SimpleNamespace(
            constants=SimpleNamespace(MAX_BLOCK_COST_CLVM=11_000_000_000),
            dl_store=SimpleNamespace(
                get_singleton_record=AsyncMock(
                    return_value=SimpleNamespace(launcher_id=LAUNCHER_ID, generation=uint32(3))
                ),
                add_singleton_record=self.add_singleton_record,
            ),
            wallet_node=SimpleNamespace(get_timestamp_for_height=AsyncMock(return_value=uint64(42))),
            _add_subscriptions=self._add_subscriptions,
        )


class _FakeNode:
    def __init__(
        self,
        atom: bytes | None = None,
        pair: tuple[_FakeNode, _FakeNode] | None = None,
        counter: list[int] | None = None,
    ) -> None:
        self._atom = atom
        self.pair = pair
        self._counter = counter

    @property
    def atom(self) -> bytes | None:
        if self._atom is None:
            return None
        assert self._counter is not None
        self._counter[0] += len(self._atom)
        return bytes(self._atom)


def _dag(depth: int = 30, leaf: bytes = b"leaf") -> Program:
    node = Program.to(leaf)
    for _ in range(depth):
        node = node.cons(node)
    return node


def _condition(
    puzzle_hash: bytes32 = FULL_PH,
    amount: int = 1,
    memos: Any = None,
    opcode: Any = CREATE_COIN,
) -> Program:
    if memos is None:
        memos = [bytes(HINT), bytes(ROOT), bytes(INNER)]
    return Program.to([opcode, bytes(puzzle_hash), amount, memos])


async def _run(
    wallet: _FakeWallet,
    conditions: CLVMStorage,
) -> tuple[CoinSpend, bytes32]:
    parent_coin = Coin(PARENT_NAME, bytes32(b"\x22" * 32), uint64(1))
    parent_spend = make_spend(parent_coin, Program.to(0), Program.to(0))
    with (
        patch("chia.data_layer.data_layer_wallet.match_dl_singleton", return_value=(True, iter(()))),
        patch("chia.data_layer.data_layer_wallet.run_with_cost", return_value=(0, conditions)),
    ):
        await DataLayerWallet.singleton_removed(cast(DataLayerWallet, wallet), parent_spend, uint32(10))
    return parent_spend, parent_coin.name()


def _warning_text(log: MagicMock) -> str:
    return " ".join(str(arg) for call in log.warning.call_args_list for arg in call.args)


def _run_generator(source: str, args: list[Any], max_cost: int = 100_000_000) -> CLVMStorage:
    program = bytes.fromhex(compile_chialisp(source))
    _cost, result = run_chia_program(program, bytes(Program.to(args)), max_cost, 0)
    return cast(CLVMStorage, result)


def _shape_source(shape: str) -> str:
    if shape == "(1 B B B)":
        condition = "(list (q . 1) b b b)"
    elif shape == "((1) B B B)":
        condition = "(list (list (q . 1)) b b b)"
    else:
        assert shape == "(51 B 2 B)"
        condition = "(list (q . 51) b (q . 2) b)"
    return f"""
(mod (n b)
  (defun loop (i b)
    (if (= i 0)
        ()
        (c {condition} (loop (- i 1) b))))
  (loop n b))
"""


@pytest.mark.anyio
async def test_valid_singleton_spend() -> None:
    wallet = _FakeWallet()
    conditions = Program.to([_condition(amount=7)])
    parent_spend, parent_name = await _run(wallet, conditions)

    wallet.add_singleton_record.assert_awaited_once()
    record = wallet.add_singleton_record.call_args.args[0]
    assert isinstance(record, SingletonRecord)
    assert record.coin_id == Coin(parent_name, FULL_PH, uint64(7)).name()
    assert record.launcher_id == LAUNCHER_ID
    assert record.root == ROOT
    assert record.inner_puzzle_hash == INNER
    assert record.confirmed is True
    assert record.confirmed_at_height == uint32(10)
    assert record.timestamp == uint64(42)
    assert record.generation == uint32(4)
    assert record.lineage_proof.parent_name == parent_name
    assert record.lineage_proof.amount == uint64(7)
    assert record.lineage_proof.inner_puzzle_hash is not None
    wallet._add_subscriptions.assert_awaited_once()
    assert parent_spend.coin.name() == parent_name


@pytest.mark.parametrize("dag_position", ["hint", "trailing"])
@pytest.mark.anyio
async def test_shared_dag_in_memo(dag_position: str) -> None:
    wallet = _FakeWallet()
    dag = _dag()
    if dag_position == "hint":
        memos = [dag, bytes(ROOT), bytes(INNER)]
    else:
        memos = [bytes(HINT), bytes(ROOT), bytes(INNER), dag]
    conditions = Program.to([_condition(amount=1, memos=memos)])

    start = time.monotonic()
    await _run(wallet, conditions)
    elapsed = time.monotonic() - start

    assert elapsed < 2
    wallet.add_singleton_record.assert_awaited_once()
    record = wallet.add_singleton_record.call_args.args[0]
    assert record.root == ROOT
    assert record.inner_puzzle_hash == INNER


@pytest.mark.anyio
async def test_even_create_coin_with_shared_dag_before_singleton() -> None:
    wallet = _FakeWallet()
    dag = _dag()
    first = _condition(
        puzzle_hash=OTHER_PH,
        amount=2,
        memos=[dag, bytes(OTHER_PH), bytes(OTHER_PH)],
    )
    second = _condition(amount=3)
    conditions = Program.to([first, second])

    start = time.monotonic()
    _, parent_name = await _run(wallet, conditions)
    elapsed = time.monotonic() - start

    assert elapsed < 2
    wallet.add_singleton_record.assert_awaited_once()
    record = wallet.add_singleton_record.call_args.args[0]
    assert record.root == ROOT
    assert record.inner_puzzle_hash == INNER
    assert record.coin_id == Coin(parent_name, FULL_PH, uint64(3)).name()


@pytest.mark.anyio
async def test_shared_dag_in_other_condition_type() -> None:
    wallet = _FakeWallet()
    dag = _dag()
    other = Program.to([b"h", dag, dag, dag, dag, dag])
    conditions = Program.to([other, _condition(amount=5)])

    start = time.monotonic()
    await _run(wallet, conditions)
    elapsed = time.monotonic() - start

    assert elapsed < 2
    wallet.add_singleton_record.assert_awaited_once()
    record = wallet.add_singleton_record.call_args.args[0]
    assert record.root == ROOT
    assert record.inner_puzzle_hash == INNER


@pytest.mark.parametrize("memos", ["missing", "short"])
@pytest.mark.anyio
async def test_short_memo(memos: str) -> None:
    wallet = _FakeWallet()
    if memos == "missing":
        condition = Program.to([CREATE_COIN, bytes(FULL_PH), 1])
    else:
        condition = _condition(amount=1, memos=[bytes(HINT), bytes(ROOT)])
    conditions = Program.to([condition])

    await _run(wallet, conditions)

    wallet.add_singleton_record.assert_not_awaited()
    wallet._add_subscriptions.assert_not_awaited()
    assert "did not hint its child properly" in _warning_text(wallet.log)


@pytest.mark.anyio
async def test_melted_when_no_odd_create_coin() -> None:
    wallet = _FakeWallet()
    conditions = Program.to(
        [
            _condition(puzzle_hash=OTHER_PH, amount=2),
            Program.to([b"h", bytes(FULL_PH)]),
        ]
    )

    await _run(wallet, conditions)

    wallet.add_singleton_record.assert_not_awaited()
    wallet._add_subscriptions.assert_not_awaited()
    assert "was melted" in _warning_text(wallet.log)


@pytest.mark.anyio
async def test_melted_when_conditions_empty() -> None:
    wallet = _FakeWallet()

    await _run(wallet, Program.to([]))

    wallet.add_singleton_record.assert_not_awaited()
    assert "was melted" in _warning_text(wallet.log)


@pytest.mark.anyio
async def test_improper_conditions_list_tail() -> None:
    wallet = _FakeWallet()
    conditions = _condition(amount=1).cons(Program.to(b"tail"))

    await _run(wallet, conditions)

    wallet.add_singleton_record.assert_awaited_once()
    record = wallet.add_singleton_record.call_args.args[0]
    assert record.root == ROOT
    assert record.inner_puzzle_hash == INNER


@pytest.mark.anyio
async def test_atom_condition_skipped() -> None:
    wallet = _FakeWallet()
    conditions = Program.to([b"not-a-condition", _condition(amount=1)])

    start = time.monotonic()
    await _run(wallet, conditions)
    elapsed = time.monotonic() - start

    assert elapsed < 2
    wallet.add_singleton_record.assert_awaited_once()
    record = wallet.add_singleton_record.call_args.args[0]
    assert record.root == ROOT


@pytest.mark.anyio
async def test_empty_atom_condition_skipped() -> None:
    wallet = _FakeWallet()
    conditions = Program.to([b"", _condition(amount=1)])

    await _run(wallet, conditions)

    wallet.add_singleton_record.assert_awaited_once()
    record = wallet.add_singleton_record.call_args.args[0]
    assert record.root == ROOT


@pytest.mark.anyio
async def test_memo_list_atom_short() -> None:
    wallet = _FakeWallet()
    conditions = Program.to([_condition(amount=1, memos=b"")])

    await _run(wallet, conditions)

    wallet.add_singleton_record.assert_not_awaited()
    assert "did not hint its child properly" in _warning_text(wallet.log)


@pytest.mark.anyio
async def test_memo_list_atom_long_short_memo() -> None:
    wallet = _FakeWallet()
    conditions = Program.to([_condition(amount=1, memos=b"ab")])

    await _run(wallet, conditions)

    wallet.add_singleton_record.assert_not_awaited()
    assert "did not hint its child properly" in _warning_text(wallet.log)


@pytest.mark.parametrize("pair_position", ["root", "inner"])
@pytest.mark.anyio
async def test_pair_memo_item_shared_dag_short_memo(pair_position: str) -> None:
    wallet = _FakeWallet()
    dag = _dag()
    if pair_position == "root":
        memos = [bytes(HINT), dag, bytes(INNER)]
    else:
        memos = [bytes(HINT), bytes(ROOT), dag]
    conditions = Program.to([_condition(amount=1, memos=memos)])

    start = time.monotonic()
    await _run(wallet, conditions)
    elapsed = time.monotonic() - start

    assert elapsed < 2
    wallet.add_singleton_record.assert_not_awaited()
    assert "did not hint its child properly" in _warning_text(wallet.log)


@pytest.mark.anyio
async def test_oversized_opcode_atom_skipped() -> None:
    wallet = _FakeWallet()
    oversized = Program.to([b"x" * 100, bytes(FULL_PH), 1, [bytes(HINT), bytes(ROOT), bytes(INNER)]])
    conditions = Program.to([oversized, _condition(amount=1)])

    start = time.monotonic()
    await _run(wallet, conditions)
    elapsed = time.monotonic() - start

    assert elapsed < 2
    wallet.add_singleton_record.assert_awaited_once()
    record = wallet.add_singleton_record.call_args.args[0]
    assert record.root == ROOT
    assert record.inner_puzzle_hash == INNER


@pytest.mark.anyio
async def test_malformed_create_coin_skipped() -> None:
    wallet = _FakeWallet()
    malformed = [
        Program.to([CREATE_COIN, bytes(FULL_PH)]),
        Program.to([CREATE_COIN, bytes(FULL_PH), [1]]),
        Program.to([CREATE_COIN, [b"x"], 1, [bytes(HINT), bytes(ROOT), bytes(INNER)]]),
        Program.to([CREATE_COIN, bytes(FULL_PH), (1 << 64) + 1, [bytes(HINT), bytes(ROOT), bytes(INNER)]]),
    ]
    conditions = Program.to([*malformed, _condition(amount=1)])

    await _run(wallet, conditions)

    wallet.add_singleton_record.assert_awaited_once()
    record = wallet.add_singleton_record.call_args.args[0]
    assert record.root == ROOT
    assert record.inner_puzzle_hash == INNER


@pytest.mark.anyio
async def test_budget_exceeded_is_distinct_and_adds_no_record() -> None:
    wallet = _FakeWallet()
    fillers = [_condition(puzzle_hash=OTHER_PH, amount=2) for _ in range(100)]
    conditions = Program.to([*fillers, _condition(amount=1)])
    budget = 50

    with patch("chia.data_layer.data_layer_wallet._SINGLETON_REMOVED_READ_BUDGET", budget):
        assert _find_singleton_create_coin(conditions) is _SingletonRemovedResult.BUDGET_EXCEEDED
        await _run(wallet, conditions)

    wallet.add_singleton_record.assert_not_awaited()
    wallet._add_subscriptions.assert_not_awaited()
    warning = _warning_text(wallet.log)
    assert "exceeded the condition read budget" in warning
    assert "was melted" not in warning
    assert "did not hint its child properly" not in warning


@pytest.mark.parametrize("shape", ["(1 B B B)", "((1) B B B)", "(51 B 2 B)"])
def test_lazy_node_shapes_exhaust_budget(shape: str) -> None:
    big = b"x" * (1 << 20)
    conditions = _run_generator(_shape_source(shape), [5000, big])

    with patch("chia.data_layer.data_layer_wallet._SINGLETON_REMOVED_READ_BUDGET", 2000):
        start = time.monotonic()
        result = _find_singleton_create_coin(conditions)
        elapsed = time.monotonic() - start

    assert result is _SingletonRemovedResult.BUDGET_EXCEEDED
    assert elapsed < 10


@pytest.mark.parametrize("shape", ["opcode", "amount"])
def test_atom_length_budget_charge(shape: str) -> None:
    if shape == "opcode":
        condition = "(list b (q . 1) (q . 1) (q . 1))"
    else:
        condition = f"(list (q . 51) (q . 0x{bytes(FULL_PH).hex()}) b ())"
    source = f"""
(mod (n b)
  (defun loop (i b)
    (if (= i 0)
        ()
        (c {condition} (loop (- i 1) b))))
  (loop n b))
"""
    conditions = _run_generator(source, [100, b"x" * (1 << 20)])

    start = time.monotonic()
    result = _find_singleton_create_coin(conditions)
    elapsed = time.monotonic() - start

    assert result is _SingletonRemovedResult.BUDGET_EXCEEDED
    assert elapsed < 2


@pytest.mark.anyio
async def test_lazy_node_valid_conditions_with_shared_dag_memo() -> None:
    source = """
(mod (depth leaf ph root inner)
  (defun build (n acc ph root inner)
    (if (= n 0)
        (list (list (q . 51) ph (q . 1) (list acc root inner)))
        (build (- n 1) (c acc acc) ph root inner)))
  (build depth leaf ph root inner))
"""
    conditions = _run_generator(source, [30, b"leaf", bytes(FULL_PH), bytes(ROOT), bytes(INNER)])

    start = time.monotonic()
    result = _find_singleton_create_coin(conditions)
    elapsed = time.monotonic() - start

    assert elapsed < 2
    assert result == (FULL_PH, uint64(1), ROOT, INNER)

    wallet = _FakeWallet()
    await _run(wallet, conditions)
    wallet.add_singleton_record.assert_awaited_once()
    record = wallet.add_singleton_record.call_args.args[0]
    assert record.root == ROOT
    assert record.inner_puzzle_hash == INNER


def test_atom_copy_budget_bounds_copies() -> None:
    counter = [0]
    big_bytes = b"p" * 100_000
    big = _FakeNode(atom=big_bytes, counter=counter)
    opcode = _FakeNode(atom=CREATE_COIN, counter=counter)
    amount = _FakeNode(atom=b"\x01", counter=counter)
    nil = _FakeNode(atom=b"", counter=counter)
    conditions: _FakeNode = nil
    for _ in range(10):
        tail = _FakeNode(pair=(amount, nil), counter=counter)
        middle = _FakeNode(pair=(big, tail), counter=counter)
        condition = _FakeNode(pair=(opcode, middle), counter=counter)
        conditions = _FakeNode(pair=(condition, conditions), counter=counter)

    budget = 250_000
    with patch("chia.data_layer.data_layer_wallet._SINGLETON_REMOVED_READ_BUDGET", budget):
        result = _find_singleton_create_coin(cast(CLVMStorage, conditions))

    assert result is _SingletonRemovedResult.BUDGET_EXCEEDED
    assert 0 < counter[0] <= budget + len(big_bytes)


REMARK_LOOP_SOURCE = """
(mod (n b)
  (defun loop (i b)
    (if (= i 0)
        ()
        (c (list (q . 1) b) (loop (- i 1) b))))
  (loop n b))
"""


def test_default_read_budget_is_bounded() -> None:
    assert dl_wallet._SINGLETON_REMOVED_READ_BUDGET <= 1_000_000


@pytest.mark.anyio
async def test_default_budget_is_enforced_for_huge_lazy_condition_list() -> None:
    conditions = _run_generator(REMARK_LOOP_SOURCE, [600_000, b"x"], max_cost=2_000_000_000)

    start = time.monotonic()
    assert _find_singleton_create_coin(conditions) is _SingletonRemovedResult.BUDGET_EXCEEDED
    elapsed = time.monotonic() - start
    assert elapsed < 10

    wallet = _FakeWallet()
    await _run(wallet, conditions)

    wallet.add_singleton_record.assert_not_awaited()
    wallet._add_subscriptions.assert_not_awaited()
    warning = _warning_text(wallet.log)
    assert "exceeded the condition read budget" in warning
    assert "was melted" not in warning


@pytest.mark.anyio
async def test_default_budget_allows_moderate_lazy_condition_list() -> None:
    conditions = _run_generator(REMARK_LOOP_SOURCE, [10_000, b"x"])

    result = _find_singleton_create_coin(conditions)

    assert result is not _SingletonRemovedResult.BUDGET_EXCEEDED
    assert result is _SingletonRemovedResult.NOT_FOUND
