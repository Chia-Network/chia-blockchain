from __future__ import annotations

import itertools
import re
from dataclasses import dataclass, field, replace
from typing import Literal

import pytest
from chia_rs import G2Element
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint64

from chia._tests.util.spend_sim import CostLogger, sim_and_client
from chia.consensus.default_constants import DEFAULT_CONSTANTS
from chia.types.blockchain_format.program import Program
from chia.types.coin_spend import make_spend
from chia.types.mempool_inclusion_status import MempoolInclusionStatus
from chia.wallet.conditions import CreateCoinAnnouncement
from chia.wallet.puzzles.custody.custody_architecture import (
    MemberHint,
    MemberOrDPuz,
    MIPSComponent,
    MIPSComponentBase,
    MofN,
    MofNHint,
    MofNMerkleTree,
    MofNSolution,
    NofN_MOD,
    ProvenSpend,
    PuzzleWithRestrictions,
    PuzzleWithRestrictionsSolution,
    Restriction,
    RestrictionHint,
    UnknownMember,
    UnknownRestriction,
)
from chia.wallet.puzzles.puzzle_drivers import (
    ACSPuzzle,
    ACSSolution,
    DelegatedPuzzleAndSolution,
    NilSolution,
    UnknownPuzzle,
    UnknownSolution,
)
from chia.wallet.wallet_spend_bundle import WalletSpendBundle

BUNCH_OF_ZEROS = bytes32([0] * 32)
BUNCH_OF_ONES = bytes32([1] * 32)
BUNCH_OF_TWOS = bytes32([2] * 32)
BUNCH_OF_THREES = bytes32([3] * 32)
ANY_PROGRAM = Program.to(None)


@pytest.mark.parametrize(
    "restrictions",
    [
        # no restrictions
        [],
        # member validator
        [
            UnknownRestriction(
                restriction_hint=RestrictionHint(member_not_dpuz=True, puzhash=BUNCH_OF_ZEROS, memo=ANY_PROGRAM)
            )
        ],
        # dpuz validator
        [
            UnknownRestriction(
                restriction_hint=RestrictionHint(member_not_dpuz=False, puzhash=BUNCH_OF_ZEROS, memo=ANY_PROGRAM)
            )
        ],
        # multiple restrictions of various types
        [
            UnknownRestriction(
                restriction_hint=RestrictionHint(member_not_dpuz=True, puzhash=BUNCH_OF_ZEROS, memo=ANY_PROGRAM)
            ),
            UnknownRestriction(
                restriction_hint=RestrictionHint(member_not_dpuz=False, puzhash=BUNCH_OF_ZEROS, memo=ANY_PROGRAM)
            ),
        ],
    ],
)
@pytest.mark.parametrize(
    "puzzle",
    [
        # Custody puzzle
        UnknownMember(puzzle_hint=MemberHint(puzhash=BUNCH_OF_ZEROS, memo=ANY_PROGRAM)),
        # 1 of 2 (w/ & w/o restrictions)
        MofN(
            m=1,
            merkle_tree=MofNMerkleTree(
                nodes=[
                    PuzzleWithRestrictions(
                        nonce=1,
                        restrictions=[],
                        member=UnknownMember(puzzle_hint=MemberHint(puzhash=BUNCH_OF_ZEROS, memo=ANY_PROGRAM)),
                        _top_level=False,
                    ),
                    PuzzleWithRestrictions(
                        nonce=2,
                        restrictions=[
                            UnknownRestriction(
                                restriction_hint=RestrictionHint(
                                    member_not_dpuz=True, puzhash=BUNCH_OF_ZEROS, memo=ANY_PROGRAM
                                )
                            ),
                            UnknownRestriction(
                                restriction_hint=RestrictionHint(
                                    member_not_dpuz=True, puzhash=BUNCH_OF_ZEROS, memo=ANY_PROGRAM
                                )
                            ),
                        ],
                        member=UnknownMember(puzzle_hint=MemberHint(puzhash=BUNCH_OF_ONES, memo=ANY_PROGRAM)),
                        _top_level=False,
                    ),
                ],
            ),
        ),
        # 2 of 2 (further 1 of 1s)
        MofN(
            m=2,
            merkle_tree=MofNMerkleTree(
                nodes=[
                    PuzzleWithRestrictions(
                        nonce=1,
                        restrictions=[],
                        member=MofN(
                            m=1,
                            merkle_tree=MofNMerkleTree(
                                nodes=[
                                    PuzzleWithRestrictions(
                                        nonce=3,
                                        restrictions=[],
                                        member=UnknownMember(
                                            puzzle_hint=MemberHint(puzhash=BUNCH_OF_ZEROS, memo=ANY_PROGRAM)
                                        ),
                                        _top_level=False,
                                    )
                                ],
                            ),
                        ),
                        _top_level=False,
                    ),
                    PuzzleWithRestrictions(
                        nonce=4,
                        restrictions=[],
                        member=MofN(
                            m=1,
                            merkle_tree=MofNMerkleTree(
                                nodes=[
                                    PuzzleWithRestrictions(
                                        nonce=5,
                                        restrictions=[],
                                        member=UnknownMember(
                                            puzzle_hint=MemberHint(puzhash=BUNCH_OF_ONES, memo=ANY_PROGRAM)
                                        ),
                                        _top_level=False,
                                    )
                                ],
                            ),
                        ),
                        _top_level=False,
                    ),
                ]
            ),
        ),
    ],
)
def test_back_and_forth_hint_parsing(restrictions: list[Restriction[MemberOrDPuz]], puzzle: MIPSComponent) -> None:
    """
    This tests that a PuzzleWithRestrictions can be exported to a clvm program to be reimported from.

    This is necessary functionality to sync an unknown inner puzzle from on chain.
    """
    cwr = PuzzleWithRestrictions(
        nonce=0,
        restrictions=restrictions,
        member=puzzle,
    )

    assert PuzzleWithRestrictions.from_memo(cwr.memo) == cwr


def test_unknown_puzzle_behavior() -> None:
    """
    Once an inner puzzle is loaded from chain, all of its nodes are of the UnknownPuzzle type. To spend the puzzle,
    at least one of these nodes must be replaced with a Puzzle that implements the `.puzzle(nonce: int)` method.

    This test tests the ability to replace one or many of these nodes.
    """

    @dataclass(frozen=True)
    class PlaceholderPuzzle(MIPSComponentBase):
        @property
        def member_not_dpuz(self) -> bool:
            raise NotImplementedError  # pragma: no cover

        @property
        def memo(self) -> Program:
            raise NotImplementedError  # pragma: no cover

        @property
        def as_program(self) -> Program:
            raise NotImplementedError  # pragma: no cover

        @property
        def tree_hash_optimized(self) -> bytes32:
            assert self.nonce is not None
            return bytes32([self.nonce] * 32)

        @classmethod
        def match(cls, *, unknown_puzzle: UnknownPuzzle) -> PlaceholderPuzzle | None: ...

    # First a simple PuzzleWithRestrictions that is really just a Puzzle
    unknown_puzzle_0 = UnknownMember(puzzle_hint=MemberHint(puzhash=BUNCH_OF_ZEROS, memo=ANY_PROGRAM))
    pwr = PuzzleWithRestrictions(nonce=0, restrictions=[], member=unknown_puzzle_0)
    assert pwr.unknown_puzzles == {BUNCH_OF_ZEROS: unknown_puzzle_0}
    known_puzzles = {BUNCH_OF_ZEROS: PlaceholderPuzzle()}
    assert pwr.fill_in_unknown_puzzles(known_puzzles) == PuzzleWithRestrictions(
        nonce=0, restrictions=[], member=PlaceholderPuzzle()
    )

    # Now we add some restrictions
    unknown_restriction_1 = UnknownRestriction(
        restriction_hint=RestrictionHint(member_not_dpuz=True, puzhash=BUNCH_OF_ONES, memo=ANY_PROGRAM)
    )
    unknown_restriction_2 = UnknownRestriction(
        restriction_hint=RestrictionHint(member_not_dpuz=False, puzhash=BUNCH_OF_TWOS, memo=ANY_PROGRAM)
    )
    pwr = replace(pwr, restrictions=[unknown_restriction_1, unknown_restriction_2])
    assert pwr.unknown_puzzles == {
        BUNCH_OF_ZEROS: unknown_puzzle_0,
        BUNCH_OF_ONES: unknown_restriction_1,
        BUNCH_OF_TWOS: unknown_restriction_2,
    }
    known_puzzles = {
        BUNCH_OF_ZEROS: PlaceholderPuzzle(),
        BUNCH_OF_ONES: PlaceholderPuzzle(),
        BUNCH_OF_TWOS: PlaceholderPuzzle(),
    }
    assert pwr.fill_in_unknown_puzzles(known_puzzles) == PuzzleWithRestrictions(
        nonce=0, restrictions=[PlaceholderPuzzle(), PlaceholderPuzzle()], member=PlaceholderPuzzle()
    )

    # Now we do test an MofN recursion
    unknown_puzzle_3 = UnknownMember(puzzle_hint=MemberHint(puzhash=BUNCH_OF_THREES, memo=ANY_PROGRAM))
    pwr = replace(
        pwr,
        member=MofN(
            m=1,
            merkle_tree=MofNMerkleTree(
                nodes=[
                    PuzzleWithRestrictions(nonce=0, restrictions=[], member=unknown_puzzle_0, _top_level=False),
                    PuzzleWithRestrictions(nonce=1, restrictions=[], member=unknown_puzzle_3, _top_level=False),
                ],
            ),
        ),
    )
    assert pwr.unknown_puzzles == {
        BUNCH_OF_ZEROS: unknown_puzzle_0,
        BUNCH_OF_ONES: unknown_restriction_1,
        BUNCH_OF_TWOS: unknown_restriction_2,
        BUNCH_OF_THREES: unknown_puzzle_3,
    }
    known_puzzles = {
        BUNCH_OF_ZEROS: PlaceholderPuzzle(),
        BUNCH_OF_ONES: PlaceholderPuzzle(),
        BUNCH_OF_TWOS: PlaceholderPuzzle(),
        BUNCH_OF_THREES: PlaceholderPuzzle(),
    }
    filled_in_partial = pwr.fill_in_unknown_puzzles(
        {BUNCH_OF_ZEROS: PlaceholderPuzzle(), BUNCH_OF_ONES: PlaceholderPuzzle()}
    )
    filled_in = filled_in_partial.fill_in_unknown_puzzles(
        {BUNCH_OF_TWOS: PlaceholderPuzzle(), BUNCH_OF_THREES: PlaceholderPuzzle()}
    )
    assert filled_in == PuzzleWithRestrictions(
        nonce=0,
        restrictions=[PlaceholderPuzzle(), PlaceholderPuzzle()],
        member=MofN(
            m=1,
            merkle_tree=MofNMerkleTree(
                nodes=[
                    PuzzleWithRestrictions(nonce=0, restrictions=[], member=PlaceholderPuzzle(), _top_level=False),
                    PuzzleWithRestrictions(nonce=1, restrictions=[], member=PlaceholderPuzzle(), _top_level=False),
                ],
            ),
        ),
    )
    assert filled_in.unknown_puzzles == {}


# (mod (delegated_puzzle . rest) rest)
ACS_MEMBER = Program.to(3)
ACS_MEMBER_PH = ACS_MEMBER.get_tree_hash()


@dataclass(frozen=True)
class ACSMember(MIPSComponentBase):
    @property
    def memo(self) -> Program:
        raise NotImplementedError  # pragma: no cover

    @property
    def as_program(self) -> Program:
        # (r (c (q . nonce) ACS_MEMBER_PH))
        return Program.to([6, [4, (1, self.nonce), ACS_MEMBER]])

    @classmethod
    def match(cls, *, unknown_puzzle: UnknownPuzzle) -> ACSMember | None: ...


@dataclass(frozen=True)
class ACSDPuzValidator(MIPSComponentBase):
    member_not_dpuz: Literal[False] = field(init=False, default=False)

    @property
    def memo(self) -> Program:
        raise NotImplementedError  # pragma: no cover

    @property
    def as_program(self) -> Program:
        # (mod (dpuz . program) (a program conditions))
        return Program.to([2, 3, 2])

    @classmethod
    def match(cls, *, unknown_puzzle: UnknownPuzzle) -> ACSMember | None: ...


@pytest.mark.anyio
@pytest.mark.parametrize(
    "with_restrictions",
    [True, False],
)
async def test_m_of_n(cost_logger: CostLogger, with_restrictions: bool) -> None:
    """
    This tests the various functionality of the MofN drivers including that m of n puzzles can be constructed and solved
    for every combination of its nodes from size 1 - 5.
    """
    restrictions: list[Restriction[MemberOrDPuz]] = [ACSDPuzValidator()] if with_restrictions else []
    # TODO: This override is necessary because of this limitation
    # https://github.com/Chia-Network/chia-blockchain/blob/67d617d19e5561dd573d0a6e6014db38733c66e2/chia/full_node/mempool_manager.py#L477
    # If that doesn't exist anymore in its current form, we can remove this override.
    async with sim_and_client(defaults=DEFAULT_CONSTANTS.replace(MAX_BLOCK_COST_CLVM=uint64(5_000_000_000))) as (
        sim,
        client,
    ):
        for m in range(1, 6):  # 1 - 5 inclusive
            for n in range(m, 6):
                m_of_n = PuzzleWithRestrictions(
                    nonce=0,
                    restrictions=[],
                    member=MofN(
                        m=m,
                        merkle_tree=MofNMerkleTree(
                            nodes=[
                                PuzzleWithRestrictions(
                                    nonce=n_i, restrictions=restrictions, member=ACSMember(), _top_level=False
                                )
                                for n_i in range(n)
                            ],
                        ),
                    ),
                )

                # Farm and find coin
                await sim.farm_block(m_of_n.tree_hash)
                m_of_n_coin = (
                    await client.get_coin_records_by_puzzle_hashes([m_of_n.tree_hash], include_spent_coins=False)
                )[0].coin
                block_height = sim.block_height

                # Create two announcements to be asserted from a) the delegated puzzle b) the puzzle in the MofN
                announcement_1 = CreateCoinAnnouncement(msg=b"foo", coin_id=m_of_n_coin.name())
                announcement_2 = CreateCoinAnnouncement(msg=b"bar", coin_id=m_of_n_coin.name())

                # Test a spend of every combination of m of n
                for indexes in itertools.combinations(range(n), m):
                    proven_spends = {
                        PuzzleWithRestrictions(
                            nonce=index, restrictions=restrictions, member=ACSMember(), _top_level=False
                        ).tree_hash: ProvenSpend(
                            puzzle_reveal=PuzzleWithRestrictions(
                                nonce=index, restrictions=restrictions, member=ACSMember(), _top_level=False
                            ).program,
                            solution=PuzzleWithRestrictionsSolution(
                                dpuz_validator_solutions=[NilSolution()] if with_restrictions else [],
                                member_solution=ACSSolution(
                                    conditions=[
                                        announcement_1,
                                        announcement_2.corresponding_assertion(),
                                    ]
                                ),
                            ),
                        )
                        for index in indexes
                    }
                    assert isinstance(m_of_n.member, MofN)
                    result = await client.push_tx(
                        cost_logger.add_cost(
                            f"M={m}, N={n}, indexes={indexes}{'w/ res.' if with_restrictions else ''}",
                            WalletSpendBundle(
                                [
                                    make_spend(
                                        m_of_n_coin,
                                        m_of_n.program,
                                        PuzzleWithRestrictionsSolution(
                                            member_solution=MofNSolution(
                                                puzzle=m_of_n.member, spends_to_prove=proven_spends
                                            ),
                                            delegated_puzzle_and_solution=DelegatedPuzzleAndSolution(
                                                puzzle=ACSPuzzle(),
                                                solution=ACSSolution(
                                                    conditions=[
                                                        announcement_2,
                                                        announcement_1.corresponding_assertion(),
                                                    ]
                                                ),
                                            ),
                                        ).program,
                                    )
                                ],
                                G2Element(),
                            ),
                        )
                    )
                    assert result == (MempoolInclusionStatus.SUCCESS, None)
                    await sim.farm_block()
                    await sim.rewind(block_height)

        # couple of error cases
        with pytest.raises(ValueError, match=re.escape("M cannot be greater than N")):
            MofN(m=50, merkle_tree=MofNMerkleTree(nodes=[]))

        with pytest.raises(ValueError, match=re.escape("M must be greater than 0")):
            MofN(m=0, merkle_tree=MofNMerkleTree(nodes=[]))

        with pytest.raises(ValueError, match=re.escape("Duplicate nodes not currently supported by MofN drivers")):
            MofN(
                m=2,
                merkle_tree=MofNMerkleTree(
                    nodes=[
                        PuzzleWithRestrictions(nonce=0, restrictions=[], member=ACSMember(), _top_level=False),
                        PuzzleWithRestrictions(nonce=0, restrictions=[], member=ACSMember(), _top_level=False),
                    ],
                ),
            )


@dataclass(frozen=True)
class ACSMemberValidator(MIPSComponentBase):
    member_not_dpuz: Literal[True] = field(init=False, default=True)

    @property
    def memo(self) -> Program:
        raise NotImplementedError  # pragma: no cover

    @property
    def as_program(self) -> Program:
        # (mod (conditions . program) (a program conditions))
        return Program.to([2, 3, 2])

    @classmethod
    def match(cls, unknown_puzzle: UnknownPuzzle) -> ACSMemberValidator | None: ...


@pytest.mark.anyio
async def test_restriction_layer(cost_logger: CostLogger) -> None:
    """
    This tests the capabilities of the optional restriction layer placed on inner puzzles.
    """
    async with sim_and_client() as (sim, client):
        pwr = PuzzleWithRestrictions(
            nonce=0,
            restrictions=[ACSMemberValidator(), ACSMemberValidator(), ACSDPuzValidator(), ACSDPuzValidator()],
            member=ACSMember(),
        )

        # Farm coin with puzzle inside
        await sim.farm_block(pwr.tree_hash)
        pwr_coin = (await client.get_coin_records_by_puzzle_hashes([pwr.tree_hash], include_spent_coins=False))[0].coin

        # Some announcements to make a ring between the delegated puzzle and the inner puzzle
        announcement_1 = CreateCoinAnnouncement(msg=b"foo", coin_id=pwr_coin.name())
        announcement_2 = CreateCoinAnnouncement(msg=b"bar", coin_id=pwr_coin.name())

        dpuz = ACSPuzzle()
        dpuzhash = dpuz.tree_hash
        result = await client.push_tx(
            cost_logger.add_cost(
                "Puzzle with 4 restrictions (2 member validators & 2 dpuz validators) all ACS",
                WalletSpendBundle(
                    [
                        make_spend(
                            pwr_coin,
                            pwr.program,
                            PuzzleWithRestrictionsSolution(
                                member_validator_solutions=[
                                    NilSolution(),
                                    # (mod conditions (r (r conditions)))
                                    # checks length >= 2
                                    UnknownSolution(program=Program.to(7)),
                                ],
                                dpuz_validator_solutions=[
                                    NilSolution(),
                                    # (mod dpuzhash (if (= dpuzhash <dpuzhash>) () (x)))
                                    # (a (i (= 1 (q . <dpuzhash>)) () (q 8)) 1)
                                    UnknownSolution(
                                        program=Program.to([2, [3, [9, 1, (1, dpuzhash)], None, [1, 8]], 1])
                                    ),
                                ],
                                member_solution=ACSSolution(
                                    conditions=[
                                        announcement_1,
                                        announcement_2.corresponding_assertion(),
                                    ]
                                ),
                                delegated_puzzle_and_solution=DelegatedPuzzleAndSolution(
                                    puzzle=dpuz,
                                    solution=ACSSolution(
                                        conditions=[announcement_2, announcement_1.corresponding_assertion()]
                                    ),
                                ),
                            ).program,
                        )
                    ],
                    G2Element(),
                ),
            )
        )
        assert result == (MempoolInclusionStatus.SUCCESS, None)


def test_pwr_errors() -> None:
    PuzzleWithRestrictions.from_memo(  # sanity check
        Program.to((PuzzleWithRestrictions.spec_namespace, [0, [], None, [bytes32.zeros, None]]))
    )
    with pytest.raises(ValueError, match=re.escape("Attempting to parse a memo that does not belong to this spec")):
        PuzzleWithRestrictions.from_memo(Program.to("atom"))

    with pytest.raises(ValueError, match=re.escape("Attempting to parse a memo that does not belong to this spec")):
        PuzzleWithRestrictions.from_memo(Program.to(("not the namespace", None)))


def test_custody_errors() -> None:
    with pytest.raises(
        ValueError, match=re.escape("Trying to create a hint for an unknown member without the hinted memo")
    ):
        MemberHint(puzhash=BUNCH_OF_ZEROS, memo=None).to_program()

    with pytest.raises(
        ValueError, match=re.escape("Trying to create a memo for an unknown member without the hinted memo")
    ):
        _ = UnknownMember(puzzle_hint=MemberHint(puzhash=BUNCH_OF_ZEROS, memo=None)).memo

    with pytest.raises(
        ValueError, match=re.escape("Trying to create a hint for an unknown restriction without the hinted memo")
    ):
        RestrictionHint(member_not_dpuz=True, puzhash=BUNCH_OF_ZEROS, memo=None).to_program()

    with pytest.raises(
        ValueError, match=re.escape("Trying to create a memo for an unknown restriction without the hinted memo")
    ):
        _ = UnknownRestriction(
            restriction_hint=RestrictionHint(member_not_dpuz=True, puzhash=BUNCH_OF_ZEROS, memo=None)
        ).memo

    with pytest.raises(ValueError, match=re.escape("Must specify either known nodes or known root")):
        MofNMerkleTree()

    with pytest.raises(ValueError, match=re.escape("Nodes must be known to generate a proof")):
        MofNMerkleTree(known_root=BUNCH_OF_ZEROS).generate_m_of_n_proof({})

    with pytest.raises(ValueError, match=re.escape("Trying to create a m-of-n hint with no member memos")):
        MofNHint(m=1, member_memos=None).to_program()

    with pytest.raises(ValueError, match=re.escape("M cannot be greater than N")):
        MofN(m=50, merkle_tree=MofNMerkleTree(nodes=[]))

    with pytest.raises(ValueError, match=re.escape("M must be greater than 0")):
        MofN(m=0, merkle_tree=MofNMerkleTree(nodes=[]))

    with pytest.raises(ValueError, match=re.escape("Top-level nodes are not supported by MofN drivers")):
        MofN(
            m=1,
            merkle_tree=MofNMerkleTree(
                nodes=[PuzzleWithRestrictions(nonce=0, restrictions=[], member=ACSMember())],
            ),
        )

    with pytest.raises(ValueError, match=re.escape("Duplicate nodes not currently supported by MofN drivers")):
        MofN(
            m=2,
            merkle_tree=MofNMerkleTree(
                nodes=[
                    PuzzleWithRestrictions(nonce=0, restrictions=[], member=ACSMember(), _top_level=False),
                    PuzzleWithRestrictions(nonce=0, restrictions=[], member=ACSMember(), _top_level=False),
                ],
            ),
        )

    with pytest.raises(ValueError, match=re.escape("Merkle tree shape is unknown")):
        _ = MofN(m=1, merkle_tree=MofNMerkleTree(known_root=BUNCH_OF_ZEROS)).nodes

    with pytest.raises(ValueError, match=re.escape("OneOfN proof is not supported for MofN trees")):
        _ = MofN(
            m=2,
            merkle_tree=MofNMerkleTree(
                nodes=[
                    PuzzleWithRestrictions(nonce=0, restrictions=[], member=ACSMember(), _top_level=False),
                    PuzzleWithRestrictions(nonce=1, restrictions=[], member=ACSMember(), _top_level=False),
                ],
            ),
        ).tree_for_one_of_n_proof

    with pytest.raises(ValueError, match=re.escape("Must prove as many spends as the M value")):
        MofNSolution(
            puzzle=MofN(
                m=1,
                merkle_tree=MofNMerkleTree(
                    nodes=[PuzzleWithRestrictions(nonce=0, restrictions=[], member=ACSMember(), _top_level=False)],
                ),
            ),
            spends_to_prove={},
        )

    with pytest.raises(
        ValueError, match=re.escape("Do not set nonces on members or restrictions, only on PuzzleWithRestrictions")
    ):
        PuzzleWithRestrictions(nonce=0, restrictions=[], member=ACSMember().with_nonce(1))

    with pytest.raises(
        ValueError, match=re.escape("Do not set nonces on members or restrictions, only on PuzzleWithRestrictions")
    ):
        PuzzleWithRestrictions(
            nonce=0,
            restrictions=[
                UnknownRestriction(
                    restriction_hint=RestrictionHint(member_not_dpuz=True, puzhash=BUNCH_OF_ZEROS, memo=ANY_PROGRAM)
                ).with_nonce(1)
            ],
            member=ACSMember(),
        )

    with pytest.raises(ValueError, match=re.escape("Attempting to parse a memo that does not belong to this spec")):
        PuzzleWithRestrictions.from_memo(Program.to("atom"))

    with pytest.raises(ValueError, match=re.escape("Attempting to parse a memo that does not belong to this spec")):
        PuzzleWithRestrictions.from_memo(Program.to(("not the namespace", None)))


def test_match() -> None:
    # PuzzleWithRestrictions: reject non-INDEX_WRAPPER puzzles
    assert PuzzleWithRestrictions.match(unknown_puzzle=UnknownPuzzle(known_program=Program.to(1))) is None

    # PuzzleWithRestrictions: top-level, no restrictions
    pwr = PuzzleWithRestrictions(nonce=7, restrictions=[], member=ACSMember())
    assert PuzzleWithRestrictions.match(unknown_puzzle=UnknownPuzzle(known_program=pwr.program)) == (
        PuzzleWithRestrictions(
            nonce=7,
            restrictions=[],
            member=UnknownMember(
                puzzle_hint=MemberHint(puzhash=ACSMember().with_nonce(7).tree_hash, memo=None),
            ),
        )
    )

    # PuzzleWithRestrictions: nested (_top_level=False) with member and dpuz restrictions
    nested_pwr = PuzzleWithRestrictions(
        nonce=3,
        restrictions=[ACSMemberValidator(), ACSDPuzValidator()],
        member=ACSMember(),
        _top_level=False,
    )
    assert PuzzleWithRestrictions.match(unknown_puzzle=UnknownPuzzle(known_program=nested_pwr.program)) == (
        PuzzleWithRestrictions(
            nonce=3,
            restrictions=[
                UnknownRestriction(
                    restriction_hint=RestrictionHint(
                        member_not_dpuz=True,
                        puzhash=ACSMemberValidator().with_nonce(3).tree_hash,
                        memo=Program.to(None),
                    )
                ),
                UnknownRestriction(
                    restriction_hint=RestrictionHint(
                        member_not_dpuz=False,
                        puzhash=ACSDPuzValidator().with_nonce(3).tree_hash,
                        memo=Program.to(None),
                    )
                ),
            ],
            member=UnknownMember(
                puzzle_hint=MemberHint(puzhash=ACSMember().with_nonce(3).tree_hash, memo=None),
            ),
            _top_level=False,
        )
    )

    # MofN: reject unrelated puzzles
    assert MofN.match(unknown_puzzle=UnknownPuzzle(known_program=Program.to(1))) is None
    assert MofN.match(unknown_puzzle=UnknownPuzzle(known_program=NofN_MOD.curry([Program.to(1)]))) is None

    # MofN: 1-of-N matches as OneOfN with known root only
    one_of_n = MofN(
        m=1,
        merkle_tree=MofNMerkleTree(
            nodes=[
                PuzzleWithRestrictions(nonce=0, restrictions=[], member=ACSMember(), _top_level=False),
                PuzzleWithRestrictions(nonce=1, restrictions=[], member=ACSMember(), _top_level=False),
            ],
        ),
    )
    assert MofN.match(unknown_puzzle=UnknownPuzzle(known_program=one_of_n.program)) == MofN(
        m=1, merkle_tree=MofNMerkleTree(known_root=one_of_n.merkle_tree.root)
    )

    # MofN: M-of-N (1 < M < N) matches with known root only
    m_of_n = MofN(
        m=2,
        merkle_tree=MofNMerkleTree(
            nodes=[
                PuzzleWithRestrictions(nonce=0, restrictions=[], member=ACSMember(), _top_level=False),
                PuzzleWithRestrictions(nonce=1, restrictions=[], member=ACSMember(), _top_level=False),
                PuzzleWithRestrictions(nonce=2, restrictions=[], member=ACSMember(), _top_level=False),
            ],
        ),
    )
    assert MofN.match(unknown_puzzle=UnknownPuzzle(known_program=m_of_n.program)) == MofN(
        m=2, merkle_tree=MofNMerkleTree(known_root=m_of_n.merkle_tree.root)
    )

    # MofN: N-of-N matches by recursively matching each member as PuzzleWithRestrictions
    n_of_n = MofN(
        m=2,
        merkle_tree=MofNMerkleTree(
            nodes=[
                PuzzleWithRestrictions(nonce=0, restrictions=[], member=ACSMember(), _top_level=False),
                PuzzleWithRestrictions(nonce=1, restrictions=[], member=ACSMember(), _top_level=False),
            ],
        ),
    )
    assert MofN.match(unknown_puzzle=UnknownPuzzle(known_program=n_of_n.program)) == MofN(
        m=2,
        merkle_tree=MofNMerkleTree(
            nodes=[
                PuzzleWithRestrictions(
                    nonce=0,
                    restrictions=[],
                    member=UnknownMember(
                        puzzle_hint=MemberHint(puzhash=ACSMember().with_nonce(0).tree_hash, memo=None),
                    ),
                    _top_level=False,
                ),
                PuzzleWithRestrictions(
                    nonce=1,
                    restrictions=[],
                    member=UnknownMember(
                        puzzle_hint=MemberHint(puzhash=ACSMember().with_nonce(1).tree_hash, memo=None),
                    ),
                    _top_level=False,
                ),
            ],
        ),
    )

    # PuzzleWithRestrictionsSolution: atoms are unmatched; cons cells wrap as UnknownSolution
    assert PuzzleWithRestrictionsSolution.match(unknown_solution=UnknownSolution(program=Program.to(1))) is None
    solution_program = Program.to([1, 2, 3])
    assert PuzzleWithRestrictionsSolution.match(
        unknown_solution=UnknownSolution(program=solution_program)
    ) == PuzzleWithRestrictionsSolution(member_solution=UnknownSolution(program=solution_program))
