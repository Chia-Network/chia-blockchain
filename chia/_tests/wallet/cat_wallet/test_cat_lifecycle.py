from __future__ import annotations

import pytest
from chia_rs import AugSchemeMPL, G2Element, PrivateKey
from chia_rs.sized_ints import uint64

from chia._tests.clvm.benchmark_costs import cost_of_spend_bundle
from chia._tests.clvm.test_puzzles import secret_exponent_for_index
from chia._tests.conftest import ConsensusMode
from chia._tests.util.spend_sim import CostLogger, SimClient, SpendSim, sim_and_client
from chia.types.blockchain_format.coin import Coin
from chia.types.blockchain_format.program import Program
from chia.types.coin_spend import make_spend
from chia.types.mempool_inclusion_status import MempoolInclusionStatus
from chia.util.casts import int_to_bytes
from chia.util.errors import Err
from chia.wallet.cat_wallet.cat_utils import (
    CAT,
    CATPuzzle,
    SpendableCAT,
    TAILCondition,
    unsigned_spend_bundle_for_spendable_cats,
)
from chia.wallet.conditions import CreateCoin
from chia.wallet.lineage_proof import LineageProof
from chia.wallet.puzzles.puzzle_drivers import ACS, ACS_PH, ACSPuzzle, ACSSolution, UnknownPuzzle, UnknownSolution
from chia.wallet.puzzles.tails import DelegatedLimitations, EverythingWithSig, GenesisById, GenesisByPuzhash
from chia.wallet.wallet_spend_bundle import WalletSpendBundle

NO_LINEAGE_PROOF = LineageProof()


async def do_spend(
    sim: SpendSim,
    sim_client: SimClient,
    tail: Program,
    coins: list[Coin],
    lineage_proofs: list[LineageProof],
    inner_solutions: list[ACSSolution],
    expected_result: tuple[MempoolInclusionStatus, Err | None],
    reveal_limitations_program: bool = True,
    signatures: list[G2Element] = [],
    extra_deltas: list[int] | None = None,
    additional_spends: list[WalletSpendBundle] = [],
    limitations_solutions: list[Program] | None = None,
    cost_logger: CostLogger | None = None,
    cost_log_msg: str = "",
) -> int:
    if limitations_solutions is None:
        limitations_solutions = [Program.to([])] * len(coins)
    if extra_deltas is None:
        extra_deltas = [0] * len(coins)

    tail_hash = tail.get_tree_hash()
    spendable_cat_list: list[SpendableCAT[ACSPuzzle]] = []
    for coin, innersol, proof, limitations_solution, extra_delta in zip(
        coins, inner_solutions, lineage_proofs, limitations_solutions, extra_deltas
    ):
        spendable_cat_list.append(
            SpendableCAT(
                cat=CAT(
                    coin=coin,
                    tail_hash=tail_hash,
                    inner_puzzle=ACSPuzzle(),
                    lineage_proof=proof,
                ),
                inner_solution=innersol,
                limitations_solution=limitations_solution,
                extra_delta=extra_delta,
                limitations_program_reveal=tail if reveal_limitations_program else Program.to([]),
            )
        )

    spend_bundle = unsigned_spend_bundle_for_spendable_cats(spendable_cat_list)
    agg_sig = AugSchemeMPL.aggregate(signatures)
    final_bundle = WalletSpendBundle.aggregate(
        [*additional_spends, spend_bundle, WalletSpendBundle([], agg_sig)]  # "Signing" the spend bundle
    )
    if cost_logger is not None:
        final_bundle = cost_logger.add_cost(cost_log_msg, final_bundle)
    result = await sim_client.push_tx(final_bundle)
    assert result == expected_result
    cost = cost_of_spend_bundle(spend_bundle)
    await sim.farm_block()
    return cost


@pytest.mark.limit_consensus_modes(allowed=[ConsensusMode.HARD_FORK_2_0])
@pytest.mark.anyio
async def test_cat_mod(cost_logger: CostLogger, consensus_mode: ConsensusMode) -> None:
    async with sim_and_client() as (sim, sim_client):
        tail = Program.to([])
        checker_solution = Program.to([])
        cat_puzzle = CATPuzzle(tail_hash=tail.get_tree_hash(), inner_puzzle=ACSPuzzle())
        cat_ph = cat_puzzle.program.get_tree_hash()
        await sim.farm_block(cat_ph)
        starting_coin = (await sim_client.get_coin_records_by_puzzle_hash(cat_ph))[0].coin

        # Testing the eve spend
        await do_spend(
            sim,
            sim_client,
            tail,
            [starting_coin],
            [NO_LINEAGE_PROOF],
            [
                ACSSolution(
                    conditions=[
                        CreateCoin(puzzle_hash=ACS_PH, amount=uint64(starting_coin.amount - 3), memos=[b"memo"]),
                        CreateCoin(puzzle_hash=ACS_PH, amount=uint64(1)),
                        CreateCoin(puzzle_hash=ACS_PH, amount=uint64(2)),
                        TAILCondition(
                            puzzle=UnknownPuzzle(known_program=tail),
                            solution=UnknownSolution(program=checker_solution),
                        ),
                    ]
                )
            ],
            (MempoolInclusionStatus.SUCCESS, None),
            limitations_solutions=[checker_solution],
            cost_logger=cost_logger,
            cost_log_msg="Cat Eve Spend + create three children (TAIL: ())",
        )

        # There's 4 total coins at this point. A farming reward and the three children of the spend above.

        # Testing a combination of two
        coins = [
            record.coin
            for record in (await sim_client.get_coin_records_by_puzzle_hash(cat_ph, include_spent_coins=False))
        ]
        coins = [coins[0], coins[1]]
        await do_spend(
            sim,
            sim_client,
            tail,
            coins,
            [NO_LINEAGE_PROOF] * 2,
            [
                ACSSolution(
                    conditions=[
                        CreateCoin(puzzle_hash=ACS_PH, amount=uint64(coins[0].amount + coins[1].amount)),
                        TAILCondition(
                            puzzle=UnknownPuzzle(known_program=tail),
                            solution=UnknownSolution(program=checker_solution),
                        ),
                    ]
                ),
                ACSSolution(
                    conditions=[
                        TAILCondition(
                            puzzle=UnknownPuzzle(known_program=tail),
                            solution=UnknownSolution(program=checker_solution),
                        )
                    ]
                ),
            ],
            (MempoolInclusionStatus.SUCCESS, None),
            limitations_solutions=[checker_solution] * 2,
            cost_logger=cost_logger,
            cost_log_msg="Cat Spend x2 + create one child (TAIL: ())",
        )

        # Testing a combination of three
        coins = [
            record.coin
            for record in (await sim_client.get_coin_records_by_puzzle_hash(cat_ph, include_spent_coins=False))
        ]
        total_amount = uint64(sum(c.amount for c in coins))
        await do_spend(
            sim,
            sim_client,
            tail,
            coins,
            [NO_LINEAGE_PROOF] * 3,
            [
                ACSSolution(
                    conditions=[
                        CreateCoin(puzzle_hash=ACS_PH, amount=total_amount),
                        TAILCondition(
                            puzzle=UnknownPuzzle(known_program=tail),
                            solution=UnknownSolution(program=checker_solution),
                        ),
                    ]
                ),
                ACSSolution(
                    conditions=[
                        TAILCondition(
                            puzzle=UnknownPuzzle(known_program=tail),
                            solution=UnknownSolution(program=checker_solution),
                        )
                    ]
                ),
                ACSSolution(
                    conditions=[
                        TAILCondition(
                            puzzle=UnknownPuzzle(known_program=tail),
                            solution=UnknownSolution(program=checker_solution),
                        )
                    ]
                ),
            ],
            (MempoolInclusionStatus.SUCCESS, None),
            limitations_solutions=[checker_solution] * 3,
            cost_logger=cost_logger,
            cost_log_msg="Cat Spend x3 + create one child (TAIL: ())",
        )

        # Spend with a standard lineage proof
        parent_coin = coins[0]  # The first one is the one we didn't light on fire
        lineage_proof = LineageProof(parent_coin.parent_coin_info, ACS_PH, uint64(parent_coin.amount))
        await do_spend(
            sim,
            sim_client,
            tail,
            [(await sim_client.get_coin_records_by_puzzle_hash(cat_ph, include_spent_coins=False))[0].coin],
            [lineage_proof],
            [ACSSolution(conditions=[CreateCoin(puzzle_hash=ACS_PH, amount=total_amount)])],
            (MempoolInclusionStatus.SUCCESS, None),
            reveal_limitations_program=False,
            cost_logger=cost_logger,
            cost_log_msg="Cat Spend + create one child",
        )

        # Melt some value
        await do_spend(
            sim,
            sim_client,
            tail,
            [(await sim_client.get_coin_records_by_puzzle_hash(cat_ph, include_spent_coins=False))[0].coin],
            [NO_LINEAGE_PROOF],
            [
                ACSSolution(
                    conditions=[
                        CreateCoin(puzzle_hash=ACS_PH, amount=uint64(total_amount - 1)),
                        TAILCondition(
                            puzzle=UnknownPuzzle(known_program=tail),
                            solution=UnknownSolution(program=checker_solution),
                        ),
                    ]
                )
            ],
            (MempoolInclusionStatus.SUCCESS, None),
            extra_deltas=[-1],
            limitations_solutions=[checker_solution],
            cost_logger=cost_logger,
            cost_log_msg="Cat Spend (Melt) + create one child (TAIL: ())",
        )

        # Mint some value
        await sim.farm_block(ACS_PH)
        acs_coin = (await sim_client.get_coin_records_by_puzzle_hash(ACS_PH, include_spent_coins=False))[0].coin
        acs_bundle = WalletSpendBundle([make_spend(acs_coin, ACS, ACSSolution(conditions=[]).program)], G2Element())
        await do_spend(
            sim,
            sim_client,
            tail,
            [(await sim_client.get_coin_records_by_puzzle_hash(cat_ph, include_spent_coins=False))[0].coin],
            [NO_LINEAGE_PROOF],
            [
                ACSSolution(
                    conditions=[
                        CreateCoin(puzzle_hash=ACS_PH, amount=total_amount),
                        TAILCondition(
                            puzzle=UnknownPuzzle(known_program=tail),
                            solution=UnknownSolution(program=checker_solution),
                        ),
                    ]
                )
            ],  # We subtracted 1 last time so it's normal now
            (MempoolInclusionStatus.SUCCESS, None),
            extra_deltas=[1],
            additional_spends=[acs_bundle],
            limitations_solutions=[checker_solution],
            cost_logger=cost_logger,
            cost_log_msg="ACS burn + Cat Spend (Mint) + create one child (TAIL: ())",
        )


@pytest.mark.limit_consensus_modes(allowed=[ConsensusMode.HARD_FORK_2_0])
@pytest.mark.anyio
async def test_complex_spend(cost_logger: CostLogger, consensus_mode: ConsensusMode) -> None:
    async with sim_and_client() as (sim, sim_client):
        tail = Program.to([])
        checker_solution = Program.to([])
        cat_puzzle = CATPuzzle(tail_hash=tail.get_tree_hash(), inner_puzzle=ACSPuzzle())
        cat_ph = cat_puzzle.program.get_tree_hash()
        await sim.farm_block(cat_ph)
        await sim.farm_block(cat_ph)

        cat_records = await sim_client.get_coin_records_by_puzzle_hash(cat_ph, include_spent_coins=False)
        parent_of_mint = cat_records[0].coin
        parent_of_melt = cat_records[1].coin
        eve_to_mint = cat_records[2].coin
        eve_to_melt = cat_records[3].coin

        # Spend two of them to make them non-eve
        await do_spend(
            sim,
            sim_client,
            tail,
            [parent_of_mint, parent_of_melt],
            [NO_LINEAGE_PROOF, NO_LINEAGE_PROOF],
            [
                ACSSolution(
                    conditions=[
                        CreateCoin(puzzle_hash=ACS_PH, amount=uint64(parent_of_mint.amount)),
                        TAILCondition(
                            puzzle=UnknownPuzzle(known_program=tail),
                            solution=UnknownSolution(program=checker_solution),
                        ),
                    ]
                ),
                ACSSolution(
                    conditions=[
                        CreateCoin(puzzle_hash=ACS_PH, amount=uint64(parent_of_melt.amount)),
                        TAILCondition(
                            puzzle=UnknownPuzzle(known_program=tail),
                            solution=UnknownSolution(program=checker_solution),
                        ),
                    ]
                ),
            ],
            (MempoolInclusionStatus.SUCCESS, None),
            limitations_solutions=[checker_solution] * 2,
            cost_logger=cost_logger,
            cost_log_msg="Cat Eve Spend x2 + create one child each (TAIL: ())",
        )

        # Make the lineage proofs for the non-eves
        mint_lineage = LineageProof(parent_of_mint.parent_coin_info, ACS_PH, uint64(parent_of_mint.amount))
        melt_lineage = LineageProof(parent_of_melt.parent_coin_info, ACS_PH, uint64(parent_of_melt.amount))

        # Find the two new coins
        all_cats = await sim_client.get_coin_records_by_puzzle_hash(cat_ph, include_spent_coins=False)
        all_cat_coins = [cr.coin for cr in all_cats]
        standard_to_mint = next(filter(lambda cr: cr.parent_coin_info == parent_of_mint.name(), all_cat_coins))
        standard_to_melt = next(filter(lambda cr: cr.parent_coin_info == parent_of_melt.name(), all_cat_coins))

        # Do the complex spend
        # We have both and eve and non-eve doing both minting and melting
        await do_spend(
            sim,
            sim_client,
            tail,
            [eve_to_mint, eve_to_melt, standard_to_mint, standard_to_melt],
            [NO_LINEAGE_PROOF, NO_LINEAGE_PROOF, mint_lineage, melt_lineage],
            [
                ACSSolution(
                    conditions=[
                        CreateCoin(puzzle_hash=ACS_PH, amount=uint64(eve_to_mint.amount + 13)),
                        TAILCondition(
                            puzzle=UnknownPuzzle(known_program=tail),
                            solution=UnknownSolution(program=checker_solution),
                        ),
                    ]
                ),
                ACSSolution(
                    conditions=[
                        CreateCoin(puzzle_hash=ACS_PH, amount=uint64(eve_to_melt.amount - 21)),
                        TAILCondition(
                            puzzle=UnknownPuzzle(known_program=tail),
                            solution=UnknownSolution(program=checker_solution),
                        ),
                    ]
                ),
                ACSSolution(
                    conditions=[
                        CreateCoin(puzzle_hash=ACS_PH, amount=uint64(standard_to_mint.amount + 21)),
                        TAILCondition(
                            puzzle=UnknownPuzzle(known_program=tail),
                            solution=UnknownSolution(program=checker_solution),
                        ),
                    ]
                ),
                ACSSolution(
                    conditions=[
                        CreateCoin(puzzle_hash=ACS_PH, amount=uint64(standard_to_melt.amount - 13)),
                        TAILCondition(
                            puzzle=UnknownPuzzle(known_program=tail),
                            solution=UnknownSolution(program=checker_solution),
                        ),
                    ]
                ),
            ],
            (MempoolInclusionStatus.SUCCESS, None),
            limitations_solutions=[checker_solution] * 4,
            extra_deltas=[13, -21, 21, -13],
            cost_logger=cost_logger,
            cost_log_msg="Cat Eve Spend x2 (mint & melt) + Cat Spend x2 (mint & melt) - one child each (TAIL: ())",
        )


@pytest.mark.limit_consensus_modes(allowed=[ConsensusMode.HARD_FORK_2_0])
@pytest.mark.anyio
async def test_genesis_by_id(cost_logger: CostLogger, consensus_mode: ConsensusMode) -> None:
    async with sim_and_client() as (sim, sim_client):
        await sim.farm_block(ACS_PH)

        starting_coin = (await sim_client.get_coin_records_by_puzzle_hash(ACS_PH))[0].coin
        tail = GenesisById.construct([Program.to(starting_coin.name())])
        checker_solution = GenesisById.solve([], {})
        cat_puzzle = CATPuzzle(tail_hash=tail.get_tree_hash(), inner_puzzle=ACSPuzzle())
        cat_ph = cat_puzzle.program.get_tree_hash()

        await sim_client.push_tx(
            WalletSpendBundle(
                [
                    make_spend(
                        starting_coin,
                        ACS,
                        ACSSolution(conditions=[CreateCoin(cat_ph, uint64(starting_coin.amount))]).program,
                    )
                ],
                G2Element(),
            )
        )
        await sim.farm_block()

        await do_spend(
            sim,
            sim_client,
            tail,
            [(await sim_client.get_coin_records_by_puzzle_hash(cat_ph, include_spent_coins=False))[0].coin],
            [NO_LINEAGE_PROOF],
            [
                ACSSolution(
                    conditions=[
                        CreateCoin(puzzle_hash=ACS_PH, amount=uint64(starting_coin.amount)),
                        TAILCondition(
                            puzzle=UnknownPuzzle(known_program=tail),
                            solution=UnknownSolution(program=checker_solution),
                        ),
                    ]
                )
            ],
            (MempoolInclusionStatus.SUCCESS, None),
            limitations_solutions=[checker_solution],
            cost_logger=cost_logger,
            cost_log_msg="Cat Eve Spend - create one child (TAIL: genesis_by_id)",
        )


@pytest.mark.limit_consensus_modes(allowed=[ConsensusMode.HARD_FORK_2_0])
@pytest.mark.anyio
async def test_genesis_by_puzhash(cost_logger: CostLogger, consensus_mode: ConsensusMode) -> None:
    async with sim_and_client() as (sim, sim_client):
        await sim.farm_block(ACS_PH)

        starting_coin = (await sim_client.get_coin_records_by_puzzle_hash(ACS_PH))[0].coin
        tail = GenesisByPuzhash.construct([Program.to(starting_coin.puzzle_hash)])
        checker_solution = GenesisByPuzhash.solve([], starting_coin.to_json_dict())
        cat_puzzle = CATPuzzle(tail_hash=tail.get_tree_hash(), inner_puzzle=ACSPuzzle())
        cat_ph = cat_puzzle.program.get_tree_hash()

        await sim_client.push_tx(
            WalletSpendBundle(
                [
                    make_spend(
                        starting_coin,
                        ACS,
                        ACSSolution(conditions=[CreateCoin(cat_ph, uint64(starting_coin.amount))]).program,
                    )
                ],
                G2Element(),
            )
        )
        await sim.farm_block()

        await do_spend(
            sim,
            sim_client,
            tail,
            [(await sim_client.get_coin_records_by_puzzle_hash(cat_ph, include_spent_coins=False))[0].coin],
            [NO_LINEAGE_PROOF],
            [
                ACSSolution(
                    conditions=[
                        CreateCoin(puzzle_hash=ACS_PH, amount=uint64(starting_coin.amount)),
                        TAILCondition(
                            puzzle=UnknownPuzzle(known_program=tail),
                            solution=UnknownSolution(program=checker_solution),
                        ),
                    ]
                )
            ],
            (MempoolInclusionStatus.SUCCESS, None),
            limitations_solutions=[checker_solution],
            cost_logger=cost_logger,
            cost_log_msg="Cat Eve Spend - create one child (TAIL: genesis_by_puzhash)",
        )


@pytest.mark.limit_consensus_modes(allowed=[ConsensusMode.HARD_FORK_2_0])
@pytest.mark.anyio
async def test_everything_with_signature(cost_logger: CostLogger, consensus_mode: ConsensusMode) -> None:
    async with sim_and_client() as (sim, sim_client):
        sk = PrivateKey.from_bytes(secret_exponent_for_index(1).to_bytes(32, "big"))
        tail = EverythingWithSig.construct([Program.to(sk.get_g1())])
        checker_solution = EverythingWithSig.solve([], {})
        cat_puzzle = CATPuzzle(tail_hash=tail.get_tree_hash(), inner_puzzle=ACSPuzzle())
        cat_ph = cat_puzzle.program.get_tree_hash()
        await sim.farm_block(cat_ph)

        # Test eve spend
        # We don't sign any message data because CLVM 0 translates to b'' apparently
        starting_coin = (await sim_client.get_coin_records_by_puzzle_hash(cat_ph))[0].coin
        signature = AugSchemeMPL.sign(sk, (starting_coin.name() + sim.defaults.AGG_SIG_ME_ADDITIONAL_DATA))

        await do_spend(
            sim,
            sim_client,
            tail,
            [starting_coin],
            [NO_LINEAGE_PROOF],
            [
                ACSSolution(
                    conditions=[
                        CreateCoin(puzzle_hash=ACS_PH, amount=uint64(starting_coin.amount)),
                        TAILCondition(
                            puzzle=UnknownPuzzle(known_program=tail),
                            solution=UnknownSolution(program=checker_solution),
                        ),
                    ]
                )
            ],
            (MempoolInclusionStatus.SUCCESS, None),
            limitations_solutions=[checker_solution],
            signatures=[signature],
            cost_logger=cost_logger,
            cost_log_msg="Cat Eve Spend - create one child (TAIL: everything_with_signature)",
        )

        # Test melting value
        coin = (await sim_client.get_coin_records_by_puzzle_hash(cat_ph, include_spent_coins=False))[0].coin
        signature = AugSchemeMPL.sign(sk, (int_to_bytes(-1) + coin.name() + sim.defaults.AGG_SIG_ME_ADDITIONAL_DATA))

        await do_spend(
            sim,
            sim_client,
            tail,
            [coin],
            [NO_LINEAGE_PROOF],
            [
                ACSSolution(
                    conditions=[
                        CreateCoin(puzzle_hash=ACS_PH, amount=uint64(coin.amount - 1)),
                        TAILCondition(
                            puzzle=UnknownPuzzle(known_program=tail),
                            solution=UnknownSolution(program=checker_solution),
                        ),
                    ]
                )
            ],
            (MempoolInclusionStatus.SUCCESS, None),
            extra_deltas=[-1],
            limitations_solutions=[checker_solution],
            signatures=[signature],
            cost_logger=cost_logger,
            cost_log_msg="Cat Spend (Melt) - create one child (TAIL: everything_with_signature)",
        )

        # Test minting value
        coin = (await sim_client.get_coin_records_by_puzzle_hash(cat_ph, include_spent_coins=False))[0].coin
        signature = AugSchemeMPL.sign(sk, (int_to_bytes(1) + coin.name() + sim.defaults.AGG_SIG_ME_ADDITIONAL_DATA))

        # Need something to fund the minting
        await sim.farm_block(ACS_PH)
        acs_coin = (await sim_client.get_coin_records_by_puzzle_hash(ACS_PH, include_spent_coins=False))[0].coin
        acs_bundle = WalletSpendBundle([make_spend(acs_coin, ACS, ACSSolution(conditions=[]).program)], G2Element())

        await do_spend(
            sim,
            sim_client,
            tail,
            [coin],
            [NO_LINEAGE_PROOF],
            [
                ACSSolution(
                    conditions=[
                        CreateCoin(puzzle_hash=ACS_PH, amount=uint64(coin.amount + 1)),
                        TAILCondition(
                            puzzle=UnknownPuzzle(known_program=tail),
                            solution=UnknownSolution(program=checker_solution),
                        ),
                    ]
                )
            ],
            (MempoolInclusionStatus.SUCCESS, None),
            extra_deltas=[1],
            limitations_solutions=[checker_solution],
            signatures=[signature],
            additional_spends=[acs_bundle],
            cost_logger=cost_logger,
            cost_log_msg="ACS Burn + Cat Spend (Mint) - create one child (TAIL: everything_with_signature)",
        )


@pytest.mark.limit_consensus_modes(allowed=[ConsensusMode.HARD_FORK_2_0])
@pytest.mark.anyio
async def test_delegated_tail(cost_logger: CostLogger, consensus_mode: ConsensusMode) -> None:
    async with sim_and_client() as (sim, sim_client):
        await sim.farm_block(ACS_PH)

        starting_coin = (await sim_client.get_coin_records_by_puzzle_hash(ACS_PH))[0].coin
        sk = PrivateKey.from_bytes(secret_exponent_for_index(1).to_bytes(32, "big"))
        tail = DelegatedLimitations.construct([Program.to(sk.get_g1())])
        cat_puzzle = CATPuzzle(tail_hash=tail.get_tree_hash(), inner_puzzle=ACSPuzzle())
        cat_ph = cat_puzzle.program.get_tree_hash()

        await sim_client.push_tx(
            WalletSpendBundle(
                [
                    make_spend(
                        starting_coin,
                        ACS,
                        ACSSolution(conditions=[CreateCoin(cat_ph, uint64(starting_coin.amount))]).program,
                    )
                ],
                G2Element(),
            )
        )
        await sim.farm_block()

        # We're signing a different tail to use here
        name_as_program = Program.to(starting_coin.name())
        new_tail = GenesisById.construct([name_as_program])
        checker_solution = DelegatedLimitations.solve(
            [name_as_program],
            {
                "signed_program": {"identifier": "genesis_by_id", "args": [str(name_as_program)]},
                "program_arguments": {},
            },
        )
        signature = AugSchemeMPL.sign(sk, new_tail.get_tree_hash())

        await do_spend(
            sim,
            sim_client,
            tail,
            [(await sim_client.get_coin_records_by_puzzle_hash(cat_ph, include_spent_coins=False))[0].coin],
            [NO_LINEAGE_PROOF],
            [
                ACSSolution(
                    conditions=[
                        CreateCoin(puzzle_hash=ACS_PH, amount=uint64(starting_coin.amount)),
                        TAILCondition(
                            puzzle=UnknownPuzzle(known_program=tail),
                            solution=UnknownSolution(program=checker_solution),
                        ),
                    ]
                )
            ],
            (MempoolInclusionStatus.SUCCESS, None),
            signatures=[signature],
            limitations_solutions=[checker_solution],
            cost_logger=cost_logger,
            cost_log_msg="Cat Eve Spend - create one child (TAIL: delegated_tail - genesis_by_id)",
        )


def test_tail_condition() -> None:
    tail = Program.to("tail")
    solution = Program.to(["args", 1])
    condition = TAILCondition(
        puzzle=UnknownPuzzle(known_program=tail),
        solution=UnknownSolution(program=solution),
    )
    assert condition.to_program() == Program.to([51, None, -113, tail, solution])

    parsed = TAILCondition.from_program(condition.to_program())
    assert parsed.puzzle.program == tail
    assert parsed.solution.program == solution
