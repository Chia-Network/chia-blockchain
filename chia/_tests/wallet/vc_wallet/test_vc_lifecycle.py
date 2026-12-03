from __future__ import annotations

import itertools
from dataclasses import replace

import pytest
from chia_rs import CoinSpend, G2Element
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint32, uint64

from chia._tests.util.spend_sim import CostLogger, sim_and_client
from chia.types.blockchain_format.coin import Coin
from chia.types.blockchain_format.program import Program, run
from chia.types.coin_spend import make_spend
from chia.types.mempool_inclusion_status import MempoolInclusionStatus
from chia.util.errors import Err
from chia.util.hash import std_hash
from chia.wallet.conditions import CreateCoin, CreateCoinAnnouncement, CreatePuzzleAnnouncement
from chia.wallet.lineage_proof import LineageProof
from chia.wallet.puzzles.puzzle_drivers import (
    ACSSolution,
    NilPuzzle,
    NilSolution,
    P2Conditions,
    UnknownPuzzle,
    UnknownSolution,
)
from chia.wallet.puzzles.singleton_drivers import SingletonCorePuzzles
from chia.wallet.puzzles.singleton_top_layer_v1_1 import (
    launch_conditions_and_coinsol,
    puzzle_for_singleton,
    solution_for_singleton,
)
from chia.wallet.vc_wallet.cr_cat_drivers import CRCAT, ProofsChecker
from chia.wallet.vc_wallet.vc_drivers import (
    ACS_TRANSFER_PROGRAM,
    STANDARD_BRICK_PUZZLE_HASH,
    CovenantLayer,
    CovenantLayerSolution,
    DidTpSolution,
    DidTransferProgram,
    EmlCovenantMorpher,
    EmlCovenantMorpherSolution,
    ExigentMetadataLayer,
    ExigentMetadataLayerSolution,
    MagicTPCondition,
    RevocationLayer,
    RevocationLayerSolution,
    StandardBrickPuzzle,
    StandardBrickPuzzleSolution,
    StdParentMorpher,
    TransferProgramCovenantAdapter,
    VCLineageProof,
    VerifiedCredential,
    VerifiedCredentialInnerPuzzle,
)
from chia.wallet.wallet_spend_bundle import WalletSpendBundle

ACS = UnknownPuzzle(known_program=Program.to([3, (1, "entropy"), 1, None]))
ACS_2 = UnknownPuzzle(known_program=Program.to([3, (1, "entropy2"), 1, None]))
ACS_PH = ACS.tree_hash
ACS_2_PH = ACS_2.tree_hash
MOCK_SINGLETON_MOD: Program = Program.to([2, 5, 11])
MOCK_SINGLETON_MOD_HASH: bytes32 = MOCK_SINGLETON_MOD.get_tree_hash()
MOCK_LAUNCHER_ID: bytes32 = bytes32.zeros
MOCK_LAUNCHER_HASH: bytes32 = bytes32([1] * 32)
MOCK_SINGLETON: Program = MOCK_SINGLETON_MOD.curry(
    (MOCK_SINGLETON_MOD_HASH, (MOCK_LAUNCHER_ID, MOCK_LAUNCHER_HASH)),
    ACS.program,
)


@pytest.mark.anyio
async def test_covenant_layer(cost_logger: CostLogger) -> None:
    async with sim_and_client() as (sim, client):
        # Create a puzzle that will not pass the initial covenant check
        FAKE_ACS = UnknownPuzzle(known_program=Program.to([3, (1, "fake"), 1, None]))
        # The output puzzle will be the same for both
        covenant_puzzle = CovenantLayer(
            initial_puzzle_hash=ACS_PH, parent_morpher=StdParentMorpher(initial_puzzle_hash=ACS_PH), inner_puzzle=ACS
        )
        matched_covenant = CovenantLayer.match(unknown_puzzle=UnknownPuzzle(known_program=covenant_puzzle.program))
        assert matched_covenant is not None
        assert matched_covenant.program == covenant_puzzle.program

        # Farm both coins
        await sim.farm_block(FAKE_ACS.tree_hash)
        await sim.farm_block(ACS_PH)

        # Find and spend both
        fake_acs_coin: Coin = (
            await client.get_coin_records_by_puzzle_hashes([FAKE_ACS.tree_hash], include_spent_coins=False)
        )[0].coin
        acs_coin: Coin = (await client.get_coin_records_by_puzzle_hashes([ACS_PH], include_spent_coins=False))[0].coin
        await client.push_tx(
            cost_logger.add_cost(
                "2x ACS spends - create one coin",
                WalletSpendBundle(
                    [
                        make_spend(
                            fake_acs_coin,
                            FAKE_ACS.program,
                            ACSSolution(
                                conditions=[
                                    CreateCoin(
                                        puzzle_hash=covenant_puzzle.tree_hash, amount=uint64(fake_acs_coin.amount)
                                    )
                                ]
                            ).program,
                        ),
                        make_spend(
                            acs_coin,
                            ACS.program,
                            ACSSolution(
                                conditions=[
                                    CreateCoin(puzzle_hash=covenant_puzzle.tree_hash, amount=uint64(acs_coin.amount))
                                ]
                            ).program,
                        ),
                    ],
                    G2Element(),
                ),
            )
        )
        await sim.farm_block()

        # Find the covenant coins with equal puzzles
        fake_acs_cov: Coin = (
            await client.get_coin_records_by_parent_ids([fake_acs_coin.name()], include_spent_coins=False)
        )[0].coin
        acs_cov: Coin = (await client.get_coin_records_by_parent_ids([acs_coin.name()], include_spent_coins=False))[
            0
        ].coin

        # With the honest coin, attempt to spend the non-eve case too soon
        result: tuple[MempoolInclusionStatus, Err | None] = await client.push_tx(
            WalletSpendBundle(
                [
                    make_spend(
                        acs_cov,
                        covenant_puzzle.program,
                        CovenantLayerSolution(
                            lineage_proof=LineageProof(
                                parent_name=acs_coin.parent_coin_info,
                                inner_puzzle_hash=ACS_PH,
                                amount=uint64(acs_coin.amount),
                            ),
                            morpher_solution=NilSolution(),
                            inner_solution=ACSSolution(
                                conditions=[CreateCoin(puzzle_hash=covenant_puzzle.tree_hash, amount=acs_coin.amount)]
                            ),
                        ).program,
                    ),
                ],
                G2Element(),
            )
        )
        assert result == (MempoolInclusionStatus.FAILED, Err.ASSERT_MY_PARENT_ID_FAILED)

        # Try the initial spend, which the fake origin coin should fail
        for parent, cov in ((fake_acs_coin, fake_acs_cov), (acs_coin, acs_cov)):
            result = await client.push_tx(
                cost_logger.add_cost(
                    "Covenant layer eve spend - one create coin",
                    WalletSpendBundle(
                        [
                            make_spend(
                                cov,
                                covenant_puzzle.program,
                                CovenantLayerSolution(
                                    lineage_proof=LineageProof(
                                        parent_name=parent.parent_coin_info, amount=uint64(parent.amount)
                                    ),
                                    morpher_solution=NilSolution(),
                                    inner_solution=ACSSolution(
                                        conditions=[
                                            CreateCoin(puzzle_hash=covenant_puzzle.tree_hash, amount=cov.amount)
                                        ]
                                    ),
                                ).program,
                            ),
                        ],
                        G2Element(),
                    ),
                )
            )
            if parent == fake_acs_coin:
                assert result == (MempoolInclusionStatus.FAILED, Err.ASSERT_MY_PARENT_ID_FAILED)
            else:
                assert result == (MempoolInclusionStatus.SUCCESS, None)

        await sim.farm_block()

        new_acs_cov: Coin = (await client.get_coin_records_by_parent_ids([acs_cov.name()], include_spent_coins=False))[
            0
        ].coin

        result = await client.push_tx(
            cost_logger.add_cost(
                "Covenant layer non-eve spend - one create coin",
                WalletSpendBundle(
                    [
                        make_spend(
                            new_acs_cov,
                            covenant_puzzle.program,
                            CovenantLayerSolution(
                                lineage_proof=LineageProof(
                                    parent_name=acs_cov.parent_coin_info,
                                    inner_puzzle_hash=ACS_PH,
                                    amount=uint64(acs_cov.amount),
                                ),
                                morpher_solution=NilSolution(),
                                inner_solution=ACSSolution(
                                    conditions=[
                                        CreateCoin(puzzle_hash=covenant_puzzle.tree_hash, amount=new_acs_cov.amount)
                                    ]
                                ),
                            ).program,
                        ),
                    ],
                    G2Element(),
                ),
            )
        )
        assert result == (MempoolInclusionStatus.SUCCESS, None)


@pytest.mark.anyio
async def test_did_tp(cost_logger: CostLogger, monkeypatch: pytest.MonkeyPatch) -> None:
    async with sim_and_client() as (sim, client):
        # Make a mock exigent metadata layer
        # Prepends new metadata and new transfer program as REMARK condition to conditions of TP
        # (mod (METADATA TP solution) (a (q . (c (c (q . 1) (c 2 (c 5 ()))) 11)) (a TP (list METADATA () solution))))
        # (a (q 4 (c (q . 1) (c 2 (c 5 ()))) 11) (a 5 (c 2 (c () (c 11 ())))))
        MOCK_OWNERSHIP_LAYER: Program = Program.fromhex(
            "ff02ffff01ff04ffff04ffff0101ffff04ff02ffff04ff05ff80808080ff0b80ffff02ff05ffff04ff02ffff04ff80ffff04ff0bff808080808080"
        )
        # Create it with mock singleton info
        monkeypatch.setattr(
            DidTransferProgram,
            "singleton_puzzles",
            SingletonCorePuzzles(
                singleton_mod=MOCK_SINGLETON_MOD,
                singleton_mod_hash_pre_computed=None,
                singleton_launcher_hash_pre_computed=MOCK_LAUNCHER_HASH,
            ),
        )
        transfer_program = DidTransferProgram()
        transfer_program_puzzle = transfer_program.program
        assert DidTransferProgram.match(unknown_puzzle=UnknownPuzzle(known_program=transfer_program_puzzle)) == (
            transfer_program
        )
        eml_puzzle: Program = MOCK_OWNERSHIP_LAYER.curry((MOCK_LAUNCHER_ID, None), transfer_program_puzzle)

        await sim.farm_block(eml_puzzle.get_tree_hash())
        eml_coin: Coin = (
            await client.get_coin_records_by_puzzle_hashes([eml_puzzle.get_tree_hash()], include_spent_coins=False)
        )[0].coin

        # Define parameters for next few spend attempts
        provider_innerpuzhash: bytes32 = ACS_PH
        my_coin_id: bytes32 = eml_coin.name()
        new_metadata: Program = Program.to("SUCCESS")
        new_tp_hash = Program.to("NEW TP").get_tree_hash()
        bad_data: bytes32 = bytes32.zeros

        # Try to update metadata and tp without any announcement
        result: tuple[MempoolInclusionStatus, Err | None] = await client.push_tx(
            WalletSpendBundle(
                [
                    make_spend(
                        eml_coin,
                        eml_puzzle,
                        Program.to(
                            [
                                DidTpSolution(
                                    provider_innerpuzhash=bad_data,
                                    my_coin_id=my_coin_id,
                                    new_metadata=new_metadata,
                                    new_transfer_program=new_tp_hash,
                                ).program
                            ]
                        ),
                    )
                ],
                G2Element(),
            )
        )
        assert result == (MempoolInclusionStatus.FAILED, Err.ASSERT_ANNOUNCE_CONSUMED_FAILED)

        # Create the "DID" now
        await sim.farm_block(MOCK_SINGLETON.get_tree_hash())
        did_coin: Coin = (
            await client.get_coin_records_by_puzzle_hashes([MOCK_SINGLETON.get_tree_hash()], include_spent_coins=False)
        )[0].coin
        did_authorization_spend: CoinSpend = make_spend(
            did_coin,
            MOCK_SINGLETON,
            Program.to(
                [
                    ACSSolution(
                        conditions=[
                            CreatePuzzleAnnouncement(
                                msg=std_hash(my_coin_id + new_metadata.get_tree_hash() + new_tp_hash)
                            )
                        ]
                    ).program
                ]
            ),
        )

        # Try to pass the wrong coin id
        result = await client.push_tx(
            WalletSpendBundle(
                [
                    make_spend(
                        eml_coin,
                        eml_puzzle,
                        Program.to(
                            [
                                DidTpSolution(
                                    provider_innerpuzhash=provider_innerpuzhash,
                                    my_coin_id=bad_data,
                                    new_metadata=new_metadata,
                                    new_transfer_program=new_tp_hash,
                                ).program
                            ]
                        ),
                    ),
                    did_authorization_spend,
                ],
                G2Element(),
            )
        )
        assert result == (MempoolInclusionStatus.FAILED, Err.ASSERT_MY_COIN_ID_FAILED)

        # Actually use announcement
        successful_spend: WalletSpendBundle = cost_logger.add_cost(
            "Fake Ownership Layer - NFT DID TP",
            WalletSpendBundle(
                [
                    make_spend(
                        eml_coin,
                        eml_puzzle,
                        Program.to(
                            [
                                DidTpSolution(
                                    provider_innerpuzhash=provider_innerpuzhash,
                                    my_coin_id=my_coin_id,
                                    new_metadata=new_metadata,
                                    new_transfer_program=new_tp_hash,
                                ).program
                            ]
                        ),
                    ),
                    did_authorization_spend,
                ],
                G2Element(),
            ),
        )
        result = await client.push_tx(successful_spend)
        assert result == (MempoolInclusionStatus.SUCCESS, None)

        remark_condition: Program = next(
            condition
            for condition in run(
                successful_spend.coin_spends[0].puzzle_reveal,
                Program.from_serialized(successful_spend.coin_spends[0].solution),
            ).as_iter()
            if condition.first() == Program.to(1)
        )
        assert remark_condition == Program.to([1, (MOCK_LAUNCHER_ID, new_metadata), new_tp_hash])


@pytest.mark.anyio
async def test_revocation_layer(cost_logger: CostLogger) -> None:
    async with sim_and_client() as (sim, client):
        # Setup and farm the puzzle
        hidden_puzzle = UnknownPuzzle(known_program=Program.to((1, [[61, 1]])))  # assert a coin announcement
        hidden_puzzle_hash: bytes32 = hidden_puzzle.tree_hash
        p2_either_puzzle = RevocationLayer(hidden_puzzle=hidden_puzzle, inner_puzzle=ACS)
        matched_revocation = RevocationLayer.match(unknown_puzzle=UnknownPuzzle(known_program=p2_either_puzzle.program))
        assert matched_revocation is not None
        assert matched_revocation.hidden_puzzle.tree_hash == hidden_puzzle_hash
        assert matched_revocation.inner_puzzle.tree_hash == ACS_PH

        await sim.farm_block(p2_either_puzzle.tree_hash)
        p2_either_coin: Coin = (
            await client.get_coin_records_by_puzzle_hashes([p2_either_puzzle.tree_hash], include_spent_coins=False)
        )[0].coin

        # Reveal the wrong puzzle
        result: tuple[MempoolInclusionStatus, Err | None] = await client.push_tx(
            WalletSpendBundle(
                [
                    make_spend(
                        p2_either_coin,
                        p2_either_puzzle.program,
                        RevocationLayerSolution(
                            puzzle_reveal=ACS,
                            inner_solution=NilSolution(),
                            hidden=True,
                        ).program,
                    )
                ],
                G2Element(),
            )
        )
        assert result == (MempoolInclusionStatus.FAILED, Err.GENERATOR_RUNTIME_ERROR)

        # Spend the hidden puzzle (make announcement fail)
        result = await client.push_tx(
            WalletSpendBundle(
                [
                    make_spend(
                        p2_either_coin,
                        p2_either_puzzle.program,
                        RevocationLayerSolution(
                            puzzle_reveal=hidden_puzzle,
                            inner_solution=UnknownSolution(Program.to(bytes32.zeros)),
                            hidden=True,
                        ).program,
                    )
                ],
                G2Element(),
            )
        )
        assert result == (MempoolInclusionStatus.FAILED, Err.ASSERT_ANNOUNCE_CONSUMED_FAILED)

        # Spend the inner puzzle
        brick_hash: bytes32 = bytes32.zeros
        wrapped_brick_hash: bytes32 = RevocationLayer(
            hidden_puzzle=UnknownPuzzle(known_tree_hash=hidden_puzzle_hash),
            inner_puzzle=UnknownPuzzle(known_tree_hash=brick_hash),
        ).tree_hash
        result = await client.push_tx(
            cost_logger.add_cost(
                "Viral backdoor spend - one create coin",
                WalletSpendBundle(
                    [
                        make_spend(
                            p2_either_coin,
                            p2_either_puzzle.program,
                            RevocationLayerSolution(
                                puzzle_reveal=ACS,
                                inner_solution=ACSSolution(
                                    conditions=[CreateCoin(puzzle_hash=brick_hash, amount=uint64(0))]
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

        assert len(await client.get_coin_records_by_puzzle_hashes([wrapped_brick_hash], include_spent_coins=False)) > 0


@pytest.mark.anyio
@pytest.mark.parametrize("num_proofs", range(1, 6))
async def test_proofs_checker(cost_logger: CostLogger, num_proofs: int) -> None:
    async with sim_and_client() as (sim, client):
        flags: list[str] = [str(i) for i in range(num_proofs)]
        proofs_checker: ProofsChecker = ProofsChecker(flags)

        # (mod (PROOFS_CHECKER proofs) (if (a PROOFS_CHECKER (list proofs)) () (x)))
        proofs_checker_runner: Program = Program.fromhex(
            "ff02ffff03ffff02ff02ffff04ff05ff808080ff80ffff01ff088080ff0180"
        ).curry(proofs_checker.as_program())
        await sim.farm_block(proofs_checker_runner.get_tree_hash())
        proof_checker_coin: Coin = (
            await client.get_coin_records_by_puzzle_hashes(
                [proofs_checker_runner.get_tree_hash()], include_spent_coins=False
            )
        )[0].coin

        block_height: uint32 = sim.block_height
        for i, proof_list in enumerate(itertools.permutations(flags, num_proofs)):
            result: tuple[MempoolInclusionStatus, Err | None] = await client.push_tx(
                cost_logger.add_cost(
                    f"Proofs Checker only - num_proofs: {num_proofs} - permutation: {i}",
                    WalletSpendBundle(
                        [
                            make_spend(
                                proof_checker_coin,
                                proofs_checker_runner,
                                Program.to([[Program.to((flag, "1")) for flag in proof_list]]),
                            )
                        ],
                        G2Element(),
                    ),
                )
            )
            assert result == (MempoolInclusionStatus.SUCCESS, None)
            await sim.farm_block()
            await sim.rewind(block_height)


@pytest.mark.anyio
@pytest.mark.parametrize("test_syncing", [True, False])
async def test_vc_lifecycle(test_syncing: bool, cost_logger: CostLogger) -> None:
    async with sim_and_client() as (sim, client):
        RUN_PUZ_PUZ: Program = Program.to([2, 1, None])  # (a 1 ()) takes a puzzle as its solution and runs it with ()
        RUN_PUZ_PUZ_PH: bytes32 = RUN_PUZ_PUZ.get_tree_hash()
        await sim.farm_block(RUN_PUZ_PUZ_PH)
        await sim.farm_block(RUN_PUZ_PUZ_PH)
        vc_fund_coin: Coin = (
            await client.get_coin_records_by_puzzle_hashes([RUN_PUZ_PUZ_PH], include_spent_coins=False)
        )[0].coin
        did_fund_coin: Coin = (
            await client.get_coin_records_by_puzzle_hashes([RUN_PUZ_PUZ_PH], include_spent_coins=False)
        )[1].coin
        other_did_fund_coin: Coin = (
            await client.get_coin_records_by_puzzle_hashes([RUN_PUZ_PUZ_PH], include_spent_coins=False)
        )[2].coin

        # Gotta make some DIDs first
        launcher_id = None
        lineage_proof = None
        did = None
        other_launcher_id = None
        other_lineage_proof = None
        other_did = None
        for fund_coin in (did_fund_coin, other_did_fund_coin):
            conditions, launcher_spend = launch_conditions_and_coinsol(
                fund_coin,
                ACS.program,
                [],
                uint64(1),
            )
            await client.push_tx(
                WalletSpendBundle(
                    [
                        make_spend(
                            fund_coin,
                            RUN_PUZ_PUZ,
                            Program.to((1, conditions)),
                        ),
                        launcher_spend,
                    ],
                    G2Element(),
                )
            )
            await sim.farm_block()
            if fund_coin == did_fund_coin:
                launcher_id = launcher_spend.coin.name()
                lineage_proof = LineageProof(
                    parent_name=launcher_spend.coin.parent_coin_info,
                    amount=uint64(launcher_spend.coin.amount),
                )
                did = (await client.get_coin_records_by_parent_ids([launcher_id], include_spent_coins=False))[0].coin
            else:
                other_launcher_id = launcher_spend.coin.name()
                other_lineage_proof = LineageProof(
                    parent_name=launcher_spend.coin.parent_coin_info,
                    amount=uint64(launcher_spend.coin.amount),
                )
                other_did = (
                    await client.get_coin_records_by_parent_ids([other_launcher_id], include_spent_coins=False)
                )[0].coin

        assert launcher_id is not None
        assert lineage_proof is not None
        assert did is not None
        assert other_launcher_id is not None
        assert other_lineage_proof is not None
        assert other_did is not None
        # Now let's launch the VC
        launch_result = VerifiedCredential.launch_vc(
            origin_coins=[vc_fund_coin],
            provider_id=launcher_id,
            new_inner_puzzle=ACS,
            memos=[bytes32.zeros],
        )
        vc = launch_result.launched_singleton
        result: tuple[MempoolInclusionStatus, Err | None] = await client.push_tx(
            cost_logger.add_cost(
                "Launch VC",
                WalletSpendBundle(
                    [
                        make_spend(
                            vc_fund_coin,
                            RUN_PUZ_PUZ,
                            P2Conditions(conditions=launch_result.necessary_conditions).program,
                        ),
                        *launch_result.necessary_spends,
                    ],
                    G2Element(),
                ),
            )
        )
        await sim.farm_block()
        assert result == (MempoolInclusionStatus.SUCCESS, None)
        if test_syncing:
            vc = VerifiedCredential.get_next_from_coin_spend(launch_result.necessary_spends[1])
        assert vc.tree_hash == vc.coin.puzzle_hash
        assert len(await client.get_coin_records_by_puzzle_hashes([vc.coin.puzzle_hash], include_spent_coins=False)) > 0

        # Update the proofs with a proper announcement
        NEW_PROOFS: Program = Program.to((("test", "1"), ("test2", "1")))
        MALICIOUS_PROOFS: Program = Program.to(("malicious", "1"))
        NEW_PROOF_HASH: bytes32 = NEW_PROOFS.get_tree_hash()
        vc = replace(vc, inner_puzzle=replace(vc.inner_puzzle, custody_puzzle=ACS))
        expected_announcement, update_spend, vc = vc.do_spend(
            ACSSolution(
                conditions=[
                    CreateCoin(ACS_2_PH, uint64(vc.coin.amount)),
                    vc.magic_condition_for_new_proofs(NEW_PROOF_HASH, ACS_PH),
                ]
            ),
            new_proof_hash=NEW_PROOF_HASH,
        )
        assert expected_announcement is not None
        for use_did, correct_did in ((False, None), (True, False), (True, True)):
            result = await client.push_tx(
                cost_logger.add_cost(
                    "Update VC proofs (eve covenant spend) - DID providing announcement",
                    WalletSpendBundle(
                        [
                            *(
                                [
                                    make_spend(
                                        did if correct_did else other_did,
                                        puzzle_for_singleton(
                                            launcher_id if correct_did else other_launcher_id,
                                            ACS.program,
                                        ),
                                        solution_for_singleton(
                                            lineage_proof if correct_did else other_lineage_proof,
                                            uint64(did.amount) if correct_did else uint64(other_did.amount),
                                            ACSSolution(
                                                conditions=[
                                                    CreateCoin(
                                                        ACS_PH,
                                                        uint64(did.amount if correct_did else other_did.amount),
                                                    ),
                                                    expected_announcement,
                                                ]
                                            ).program,
                                        ),
                                    )
                                ]
                                if use_did
                                else []
                            ),
                            update_spend,
                        ],
                        G2Element(),
                    ),
                )
            )
            if use_did:
                if correct_did:
                    assert result == (MempoolInclusionStatus.SUCCESS, None)
                else:
                    assert result == (MempoolInclusionStatus.FAILED, Err.ASSERT_ANNOUNCE_CONSUMED_FAILED)
            else:
                assert result == (MempoolInclusionStatus.FAILED, Err.ASSERT_ANNOUNCE_CONSUMED_FAILED)
        await sim.farm_block()
        if test_syncing:
            vc = VerifiedCredential.get_next_from_coin_spend(update_spend)

        # Now lets farm a funds for some CR-CATs
        await sim.farm_block(RUN_PUZ_PUZ_PH)
        await sim.farm_block(RUN_PUZ_PUZ_PH)
        cr_fund_coin_1: Coin = (
            await client.get_coin_records_by_puzzle_hashes([RUN_PUZ_PUZ_PH], include_spent_coins=False)
        )[0].coin
        cr_fund_coin_2: Coin = (
            await client.get_coin_records_by_puzzle_hashes([RUN_PUZ_PUZ_PH], include_spent_coins=False)
        )[1].coin
        cr_fund_coin_3: Coin = (
            await client.get_coin_records_by_puzzle_hashes([RUN_PUZ_PUZ_PH], include_spent_coins=False)
        )[2].coin
        cr_fund_coin_4: Coin = (
            await client.get_coin_records_by_puzzle_hashes([RUN_PUZ_PUZ_PH], include_spent_coins=False)
        )[3].coin

        # Launch the CR-CATs
        malicious_cr_1 = None
        malicious_cr_2 = None
        for cr_coin_1, cr_coin_2 in ((cr_fund_coin_1, cr_fund_coin_2), (cr_fund_coin_3, cr_fund_coin_4)):
            if cr_coin_1 == cr_fund_coin_1:
                proofs = ["malicious"]
            else:
                proofs = ["test", "test2"]
            proofs_checker: ProofsChecker = ProofsChecker(proofs)
            AUTHORIZED_PROVIDERS: list[bytes32] = [launcher_id]
            conds_1, launch_crcat_spend_1, cr_1 = CRCAT.launch(
                cr_coin_1,
                CreateCoin(ACS_PH, uint64(cr_coin_1.amount)),
                NilPuzzle(),
                NilSolution(),
                AUTHORIZED_PROVIDERS,
                proofs_checker,
            )
            conds_2, launch_crcat_spend_2, cr_2 = CRCAT.launch(
                cr_coin_2,
                CreateCoin(ACS_PH, uint64(cr_coin_2.amount)),
                NilPuzzle(),
                NilSolution(),
                AUTHORIZED_PROVIDERS,
                proofs_checker,
            )
            result = await client.push_tx(
                WalletSpendBundle(
                    [
                        make_spend(
                            cr_coin_1,
                            RUN_PUZ_PUZ,
                            P2Conditions(conditions=conds_1).program,
                        ),
                        make_spend(
                            cr_coin_2,
                            RUN_PUZ_PUZ,
                            P2Conditions(conditions=conds_2).program,
                        ),
                        launch_crcat_spend_1,
                        launch_crcat_spend_2,
                    ],
                    G2Element(),
                )
            )
            assert result == (MempoolInclusionStatus.SUCCESS, None)
            await sim.farm_block()
            if test_syncing:
                cr_1 = CRCAT.get_next_from_coin_spend(launch_crcat_spend_1)[0]
                cr_2 = CRCAT.get_next_from_coin_spend(launch_crcat_spend_2)[0]
            assert len(await client.get_coin_records_by_names([cr_1.coin.name()], include_spent_coins=False)) > 0
            assert len(await client.get_coin_records_by_names([cr_2.coin.name()], include_spent_coins=False)) > 0
            if cr_coin_1 == cr_fund_coin_1:
                malicious_cr_1 = cr_1
                malicious_cr_2 = cr_2

        assert malicious_cr_1 is not None
        assert malicious_cr_2 is not None

        for error in (
            "forget_vc",
            "make_banned_announcement",
            "use_malicious_cats",
            "attempt_honest_cat_piggyback",
            None,
        ):
            # The CR-CAT coin spends
            # Attach the ACS reveal (launch only stores the inner puzzle hash)
            cr_1_with_reveal = replace(cr_1, inner_puzzle=replace(cr_1.inner_puzzle, inner_puzzle=ACS))
            cr_2_with_reveal = replace(cr_2, inner_puzzle=replace(cr_2.inner_puzzle, inner_puzzle=ACS))
            malicious_cr_1_with_reveal = replace(
                malicious_cr_1, inner_puzzle=replace(malicious_cr_1.inner_puzzle, inner_puzzle=ACS)
            )
            malicious_cr_2_with_reveal = replace(
                malicious_cr_2, inner_puzzle=replace(malicious_cr_2.inner_puzzle, inner_puzzle=ACS)
            )
            expected_announcements, cr_cat_spends, new_crcats = CRCAT.spend_many(
                [
                    (
                        cr_1_with_reveal if error != "use_malicious_cats" else malicious_cr_1_with_reveal,
                        0,
                        ACSSolution(
                            conditions=[
                                CreateCoin(
                                    ACS_PH,
                                    cr_1.coin.amount if error != "use_malicious_cats" else malicious_cr_1.coin.amount,
                                )
                            ]
                            + (
                                [CreateCoinAnnouncement(msg=b"\xcd" + bytes(32))]
                                if error == "make_banned_announcement"
                                else []
                            )
                        ),
                    ),
                    (
                        cr_2_with_reveal if error != "use_malicious_cats" else malicious_cr_2_with_reveal,
                        0,
                        ACSSolution(
                            conditions=[
                                CreateCoin(
                                    ACS_PH,
                                    cr_2.coin.amount if error != "use_malicious_cats" else malicious_cr_2.coin.amount,
                                )
                            ]
                        ),
                    ),
                ],
                NEW_PROOFS if error != "use_malicious_cats" else MALICIOUS_PROOFS,
                NilSolution(),
                launcher_id,
                vc.launcher_id,
                vc.inner_puzzle.revocation_layer.tree_hash,
            )

            # Try to spend the coin to ourselves
            vc_with_reveal = replace(vc, inner_puzzle=replace(vc.inner_puzzle, custody_puzzle=ACS_2))
            _, auth_spend, new_vc = vc_with_reveal.do_spend(
                ACSSolution(
                    conditions=[
                        CreateCoin(ACS_PH, uint64(vc.coin.amount)),
                        CreatePuzzleAnnouncement(
                            msg=(
                                cr_1.expected_announcement()
                                if error not in {"use_malicious_cats", "attempt_honest_cat_piggyback"}
                                else malicious_cr_1.expected_announcement()
                            )
                        ),
                        CreatePuzzleAnnouncement(
                            msg=(
                                cr_2.expected_announcement()
                                if error not in {"use_malicious_cats", "attempt_honest_cat_piggyback"}
                                else malicious_cr_2.expected_announcement()
                            )
                        ),
                        *expected_announcements,
                        vc_with_reveal.standard_magic_condition(),
                    ]
                ),
            )

            result = await client.push_tx(
                cost_logger.add_cost(
                    "CR-CATx2 w/ VC announcement, Standard Proof Checker (2 flags)",
                    WalletSpendBundle(
                        [
                            *cr_cat_spends,
                            *([auth_spend] if error != "forget_vc" else []),
                        ],
                        G2Element(),
                    ),
                )
            )
            if error is None:
                assert result == (MempoolInclusionStatus.SUCCESS, None)
                if test_syncing:
                    assert all(
                        CRCAT.is_cr_cat(UnknownPuzzle(known_program=spend.puzzle_reveal))[0] for spend in cr_cat_spends
                    )
                    new_crcats = [crcat for spend in cr_cat_spends for crcat in CRCAT.get_next_from_coin_spend(spend)]
                    vc = VerifiedCredential.get_next_from_coin_spend(auth_spend)
                else:
                    vc = new_vc
                await sim.farm_block()
            elif error in {"forget_vc", "use_malicious_cats", "attempt_honest_cat_piggyback"}:
                assert result == (MempoolInclusionStatus.FAILED, Err.ASSERT_ANNOUNCE_CONSUMED_FAILED)
            elif error == "make_banned_announcement":
                assert result == (MempoolInclusionStatus.FAILED, Err.GENERATOR_RUNTIME_ERROR)

        save_point: uint32 = sim.block_height
        # Yoink the coin away from the inner puzzle
        for correct_did in (False, True):
            new_did = (
                (await client.get_coin_records_by_parent_ids([did.name()], include_spent_coins=False))[0].coin
                if correct_did
                else other_did
            )
            expected_announcement, yoink_spend = vc.activate_backdoor(ACS_PH)
            result = await client.push_tx(
                cost_logger.add_cost(
                    "VC yoink by DID provider",
                    WalletSpendBundle(
                        [
                            make_spend(
                                new_did,
                                puzzle_for_singleton(
                                    launcher_id if correct_did else other_launcher_id,
                                    ACS.program,
                                ),
                                solution_for_singleton(
                                    (
                                        LineageProof(
                                            parent_name=did.parent_coin_info,
                                            inner_puzzle_hash=ACS_PH,
                                            amount=uint64(did.amount),
                                        )
                                        if correct_did
                                        else other_lineage_proof
                                    ),
                                    uint64(new_did.amount),
                                    ACSSolution(
                                        conditions=[CreateCoin(ACS_PH, uint64(new_did.amount)), expected_announcement]
                                    ).program,
                                ),
                            ),
                            yoink_spend,
                        ],
                        G2Element(),
                    ),
                )
            )
            if correct_did:
                assert result == (MempoolInclusionStatus.SUCCESS, None)
                await sim.farm_block()
                if test_syncing:
                    with pytest.raises(ValueError):
                        VerifiedCredential.get_next_from_coin_spend(yoink_spend)
            else:
                assert result == (MempoolInclusionStatus.FAILED, Err.ASSERT_ANNOUNCE_CONSUMED_FAILED)

        # Verify the end state
        new_singletons_puzzle_reveal: Program = puzzle_for_singleton(
            vc.launcher_id,
            ExigentMetadataLayer(
                metadata=None,
                transfer_program=UnknownPuzzle(known_program=ACS_TRANSFER_PROGRAM),
                inner_puzzle=ACS,
            ).program,
        )

        assert (
            len(
                await client.get_coin_records_by_puzzle_hashes(
                    [new_singletons_puzzle_reveal.get_tree_hash()], include_spent_coins=False
                )
            )
            > 0
        )
        assert (
            len(
                await client.get_coin_records_by_names(
                    [crcat.coin.name() for crcat in new_crcats], include_spent_coins=False
                )
            )
            == 2
        )

        # Rewind to pre-yoink state
        await sim.rewind(save_point)

        vc = replace(vc, inner_puzzle=replace(vc.inner_puzzle, custody_puzzle=ACS))
        _, clear_spend, _ = vc.do_spend(
            ACSSolution(
                conditions=[
                    CreateCoin(ACS_PH, uint64(vc.coin.amount)),
                    vc.magic_condition_for_self_revoke(),
                ]
            ),
        )
        result = await client.push_tx(
            cost_logger.add_cost(
                "VC clear by user",
                WalletSpendBundle(
                    [clear_spend],
                    G2Element(),
                ),
            )
        )
        assert result == (MempoolInclusionStatus.SUCCESS, None)
        await sim.farm_block()
        if test_syncing:
            with pytest.raises(ValueError):
                VerifiedCredential.get_next_from_coin_spend(clear_spend)

        # Verify the end state
        cleared_singletons_puzzle_reveal: Program = puzzle_for_singleton(
            vc.launcher_id,
            ExigentMetadataLayer(
                metadata=None,
                transfer_program=UnknownPuzzle(known_program=ACS_TRANSFER_PROGRAM),
                inner_puzzle=vc.inner_puzzle.revocation_layer,
            ).program,
        )

        assert (
            len(
                await client.get_coin_records_by_puzzle_hashes(
                    [cleared_singletons_puzzle_reveal.get_tree_hash()], include_spent_coins=False
                )
            )
            > 0
        )


def test_magic_tp_condition() -> None:
    launcher_id = bytes32([7] * 32)
    eve_lineage = VCLineageProof(
        parent_name=bytes32([1] * 32),
        amount=uint64(1),
        parent_proof_hash=None,
    )
    steady_lineage = VCLineageProof(
        parent_name=bytes32([2] * 32),
        inner_puzzle_hash=bytes32([3] * 32),
        amount=uint64(1),
        parent_proof_hash=bytes32([4] * 32),
    )

    standard: MagicTPCondition[UnknownSolution] = MagicTPCondition(
        eml_lineage_proof=steady_lineage, launcher_id=launcher_id, tp_solution=None
    )
    parsed_standard = MagicTPCondition.from_program(standard.to_program())
    assert parsed_standard.launcher_id == launcher_id
    assert parsed_standard.tp_solution is None
    assert parsed_standard.eml_lineage_proof == steady_lineage

    eve: MagicTPCondition[UnknownSolution] = MagicTPCondition(
        eml_lineage_proof=eve_lineage, launcher_id=launcher_id, tp_solution=None
    )
    parsed_eve = MagicTPCondition.from_program(eve.to_program())
    assert parsed_eve.eml_lineage_proof.parent_name == eve_lineage.parent_name
    assert parsed_eve.eml_lineage_proof.inner_puzzle_hash is None
    assert parsed_eve.eml_lineage_proof.parent_proof_hash is None

    tp_solution = UnknownSolution(program=Program.to([ACS_PH, bytes32([5] * 32), Program.to(bytes32([6] * 32)), None]))
    with_tp = MagicTPCondition(
        eml_lineage_proof=steady_lineage,
        launcher_id=launcher_id,
        tp_solution=tp_solution,
    )
    parsed_with_tp = MagicTPCondition.from_program(with_tp.to_program())
    assert parsed_with_tp.tp_solution is not None
    assert parsed_with_tp.tp_solution == UnknownSolution(program=tp_solution.program)

    revoke = MagicTPCondition(
        eml_lineage_proof=steady_lineage,
        launcher_id=launcher_id,
        tp_solution=UnknownSolution(program=Program.to(ACS_TRANSFER_PROGRAM.get_tree_hash())),
    )
    parsed_revoke = MagicTPCondition.from_program(revoke.to_program())
    assert parsed_revoke.tp_solution is not None
    assert parsed_revoke.tp_solution.program == Program.to(ACS_TRANSFER_PROGRAM.get_tree_hash())


def test_vc_driver_match_edge_cases() -> None:

    # StandardBrickPuzzle.match
    assert StandardBrickPuzzle.match(unknown_puzzle=UnknownPuzzle(known_tree_hash=bytes32([1] * 32))) is None
    assert StandardBrickPuzzle.match(unknown_puzzle=UnknownPuzzle(known_tree_hash=STANDARD_BRICK_PUZZLE_HASH)) == (
        StandardBrickPuzzle()
    )
    assert StandardBrickPuzzle.match(unknown_puzzle=UnknownPuzzle(known_program=ACS.program)) is None
    assert StandardBrickPuzzle.match(unknown_puzzle=UnknownPuzzle(known_program=StandardBrickPuzzle().program)) == (
        StandardBrickPuzzle()
    )

    # CovenantLayer / StdParentMorpher / adapter / DID TP match failures
    assert CovenantLayer.match(unknown_puzzle=UnknownPuzzle(known_program=ACS.program)) is None
    assert StdParentMorpher.match(unknown_puzzle=UnknownPuzzle(known_program=ACS.program)) is None
    assert TransferProgramCovenantAdapter.match(unknown_puzzle=UnknownPuzzle(known_program=ACS.program)) is None
    assert DidTransferProgram.match(unknown_puzzle=UnknownPuzzle(known_program=ACS.program)) is None

    morpher = StdParentMorpher(initial_puzzle_hash=ACS_PH)
    assert StdParentMorpher.match(unknown_puzzle=UnknownPuzzle(known_program=morpher.program)) == morpher
    assert DidTransferProgram.match(unknown_puzzle=UnknownPuzzle(known_program=DidTransferProgram().program)) == (
        DidTransferProgram()
    )

    # Solution match failures (atoms / wrong arity)
    for match_cls in (
        CovenantLayerSolution,
        DidTpSolution,
        RevocationLayerSolution,
        EmlCovenantMorpherSolution,
        ExigentMetadataLayerSolution,
        StandardBrickPuzzleSolution,
    ):
        assert match_cls.match(unknown_solution=UnknownSolution(program=Program.to(1))) is None

    assert CovenantLayerSolution.match(unknown_solution=UnknownSolution(program=Program.to([1, 2]))) is None
    assert DidTpSolution.match(unknown_solution=UnknownSolution(program=Program.to([1, 2, 3]))) is None
    assert RevocationLayerSolution.match(unknown_solution=UnknownSolution(program=Program.to([1, 2]))) is None
    assert EmlCovenantMorpherSolution.match(unknown_solution=UnknownSolution(program=Program.to([1]))) is None
    assert ExigentMetadataLayerSolution.match(unknown_solution=UnknownSolution(program=Program.to([1, 2]))) is None
    assert StandardBrickPuzzleSolution.match(unknown_solution=UnknownSolution(program=Program.to([1] * 5))) is None

    # Positive solution round-trips / alternate lineage shapes
    cov_sol = CovenantLayerSolution(
        lineage_proof=LineageProof(parent_name=bytes32.zeros, amount=uint64(1)),
        morpher_solution=NilSolution(),
        inner_solution=ACSSolution(conditions=[]),
    )
    assert CovenantLayerSolution.match(unknown_solution=UnknownSolution(program=cov_sol.program)) is not None
    matched_cov = CovenantLayerSolution.match(unknown_solution=UnknownSolution(program=cov_sol.program))
    assert matched_cov is not None
    assert matched_cov.lineage_proof.parent_name == bytes32.zeros
    assert matched_cov.lineage_proof.amount == uint64(1)

    did_tp_sol = DidTpSolution(
        provider_innerpuzhash=bytes32.zeros,
        my_coin_id=bytes32([1] * 32),
        new_metadata=Program.to("meta"),
        new_transfer_program=None,
    )
    assert DidTpSolution.match(unknown_solution=UnknownSolution(program=did_tp_sol.program)) == did_tp_sol
    did_tp_sol_with_tp = replace(did_tp_sol, new_transfer_program=bytes32([2] * 32))
    assert (
        DidTpSolution.match(unknown_solution=UnknownSolution(program=did_tp_sol_with_tp.program)) == did_tp_sol_with_tp
    )

    rev_sol = RevocationLayerSolution(puzzle_reveal=ACS, inner_solution=ACSSolution(conditions=[]), hidden=False)
    matched_rev = RevocationLayerSolution.match(unknown_solution=UnknownSolution(program=rev_sol.program))
    assert matched_rev is not None
    assert matched_rev.hidden is False
    assert matched_rev.puzzle_reveal.program == ACS.program

    eml_morph_sol = EmlCovenantMorpherSolution(parent_proof_hash=None, launcher_id=bytes32.zeros)
    assert eml_morph_sol.program == Program.to([None, bytes32.zeros])
    assert EmlCovenantMorpherSolution.match(unknown_solution=UnknownSolution(program=eml_morph_sol.program)) == (
        eml_morph_sol
    )
    eml_morph_sol_hash = EmlCovenantMorpherSolution(parent_proof_hash=bytes32([3] * 32), launcher_id=bytes32.zeros)
    assert (
        EmlCovenantMorpherSolution.match(unknown_solution=UnknownSolution(program=eml_morph_sol_hash.program))
        == eml_morph_sol_hash
    )

    eml_sol = ExigentMetadataLayerSolution(inner_solution=ACSSolution(conditions=[]))
    matched_eml_sol = ExigentMetadataLayerSolution.match(unknown_solution=UnknownSolution(program=eml_sol.program))
    assert matched_eml_sol is not None
    assert matched_eml_sol.inner_solution.program == ACSSolution(conditions=[]).program

    brick_sol = StandardBrickPuzzleSolution(
        launcher_id=bytes32.zeros,
        metadata_hash=bytes32([1] * 32),
        tp_hash=bytes32([2] * 32),
        inner_puzzle_hash=bytes32([3] * 32),
        amount=uint64(1),
        eml_lineage_proof=VCLineageProof(
            parent_name=bytes32.zeros, inner_puzzle_hash=bytes32([4] * 32), amount=uint64(1), parent_proof_hash=None
        ),
        provider_innerpuzhash=bytes32([5] * 32),
        coin_id=bytes32([6] * 32),
        announcement_nonce=None,
    )
    assert StandardBrickPuzzleSolution.match(unknown_solution=UnknownSolution(program=brick_sol.program)) == brick_sol
    assert (
        StandardBrickPuzzleSolution.match(
            unknown_solution=UnknownSolution(
                program=Program.to(
                    [
                        bytes32.zeros,
                        bytes32.zeros,
                        bytes32.zeros,
                        bytes32.zeros,
                        bytes32.zeros,
                        1,
                        [bytes32.zeros, bytes32.zeros, 1],
                        None,
                        None,
                        [bytes32.zeros],  # wrong provider/coin arity
                    ]
                )
            )
        )
        is None
    )

    # EmlCovenantMorpher.match failure paths
    assert EmlCovenantMorpher.match(unknown_puzzle=UnknownPuzzle(known_program=Program.to(1))) is None
    assert EmlCovenantMorpher.match(unknown_puzzle=UnknownPuzzle(known_program=ACS.program)) is None
    morpher_puzzle = EmlCovenantMorpher(transfer_program=DidTransferProgram())
    matched_morpher = EmlCovenantMorpher.match(unknown_puzzle=UnknownPuzzle(known_program=morpher_puzzle.program))
    assert matched_morpher is not None
    assert matched_morpher.transfer_program.tree_hash == DidTransferProgram().tree_hash

    vc_puzzle = VerifiedCredentialInnerPuzzle(
        eml_lineage_proof=VCLineageProof(),
        self_launcher_id=bytes32.zeros,
        custody_puzzle=ACS,
        proof_provider=bytes32.zeros,
        proof_hash=None,
    )
    assert vc_puzzle.wrap_inner_with_backdoor() == vc_puzzle.revocation_layer.program

    # VerifiedCredentialInnerPuzzle.match failure paths
    assert VerifiedCredentialInnerPuzzle.match(unknown_puzzle=UnknownPuzzle(known_program=ACS.program)) is None
    bad_meta_eml = ExigentMetadataLayer(
        metadata=Program.to("not a pair"),
        transfer_program=UnknownPuzzle(known_program=ACS.program),
        inner_puzzle=ACS,
    )
    assert VerifiedCredentialInnerPuzzle.match(unknown_puzzle=UnknownPuzzle(known_program=bad_meta_eml.program)) is None
    wrong_tp_eml = ExigentMetadataLayer(
        metadata=Program.to((bytes32.zeros, None)),
        transfer_program=UnknownPuzzle(known_program=ACS.program),
        inner_puzzle=ACS,
    )
    assert VerifiedCredentialInnerPuzzle.match(unknown_puzzle=UnknownPuzzle(known_program=wrong_tp_eml.program)) is None
    wrong_covenant = ExigentMetadataLayer(
        metadata=Program.to((bytes32.zeros, None)),
        transfer_program=TransferProgramCovenantAdapter(inner_puzzle=ACS),
        inner_puzzle=ACS,
    )
    assert (
        VerifiedCredentialInnerPuzzle.match(unknown_puzzle=UnknownPuzzle(known_program=wrong_covenant.program)) is None
    )
    covenant_bad_morpher = ExigentMetadataLayer(
        metadata=Program.to((bytes32.zeros, None)),
        transfer_program=TransferProgramCovenantAdapter(
            inner_puzzle=CovenantLayer(
                initial_puzzle_hash=ACS_PH, parent_morpher=ACS, inner_puzzle=DidTransferProgram()
            )
        ),
        inner_puzzle=ACS,
    )
    assert (
        VerifiedCredentialInnerPuzzle.match(unknown_puzzle=UnknownPuzzle(known_program=covenant_bad_morpher.program))
        is None
    )
    covenant_bad_did = ExigentMetadataLayer(
        metadata=Program.to((bytes32.zeros, None)),
        transfer_program=TransferProgramCovenantAdapter(
            inner_puzzle=CovenantLayer(
                initial_puzzle_hash=ACS_PH,
                parent_morpher=EmlCovenantMorpher(transfer_program=DidTransferProgram()),
                inner_puzzle=ACS,
            )
        ),
        inner_puzzle=ACS,
    )
    assert (
        VerifiedCredentialInnerPuzzle.match(unknown_puzzle=UnknownPuzzle(known_program=covenant_bad_did.program))
        is None
    )
    covenant_bad_revocation = ExigentMetadataLayer(
        metadata=Program.to((bytes32.zeros, None)),
        transfer_program=vc_puzzle.transfer_program,
        inner_puzzle=ACS,
    )
    assert (
        VerifiedCredentialInnerPuzzle.match(unknown_puzzle=UnknownPuzzle(known_program=covenant_bad_revocation.program))
        is None
    )
    covenant_bad_brick = ExigentMetadataLayer(
        metadata=Program.to((bytes32.zeros, None)),
        transfer_program=vc_puzzle.transfer_program,
        inner_puzzle=RevocationLayer(inner_puzzle=ACS, hidden_puzzle=ACS),
    )
    assert (
        VerifiedCredentialInnerPuzzle.match(unknown_puzzle=UnknownPuzzle(known_program=covenant_bad_brick.program))
        is None
    )


@pytest.mark.parametrize("proof_hash", [None, bytes32([4] * 32)])
def test_vc_inner_puzzle_match_round_trip(proof_hash: bytes32 | None) -> None:
    launcher_id = bytes32([1] * 32)
    vc = VerifiedCredentialInnerPuzzle(
        eml_lineage_proof=VCLineageProof(),
        self_launcher_id=launcher_id,
        custody_puzzle=ACS,
        proof_provider=bytes32([3] * 32),
        proof_hash=proof_hash,
    )
    puzzle = replace(vc, custody_puzzle=ACS)
    matched = VerifiedCredentialInnerPuzzle.match(unknown_puzzle=UnknownPuzzle(known_program=puzzle.program))
    assert matched is not None
    assert matched.program == puzzle.program
    assert matched.tree_hash == puzzle.tree_hash == vc.tree_hash
    assert matched.has_launcher_id(launcher_id)
    assert not matched.has_launcher_id(bytes32([2] * 32))


@pytest.mark.parametrize("argument", range(12))
def test_vc_inner_puzzle_match_fixed_arguments(argument: int) -> None:
    puzzle = VerifiedCredentialInnerPuzzle(
        eml_lineage_proof=VCLineageProof(),
        self_launcher_id=bytes32([1] * 32),
        custody_puzzle=ACS,
        proof_provider=bytes32([3] * 32),
        proof_hash=None,
    )
    covenant = puzzle.transfer_program.inner_puzzle
    if argument < 7:
        first_curry, _ = covenant.parent_morpher.program.uncurry()
        mod, args = first_curry.uncurry()
        changed_args = list(args.as_iter())
        if argument < 6:
            changed_args[argument] = Program.to(bytes32([9] * 32))
        changed_first_curry = mod.curry(*changed_args)
        changed_morpher = changed_first_curry.curry(
            bytes32([9] * 32) if argument == 6 else changed_first_curry.get_tree_hash()
        )
        changed = replace(
            puzzle.construction,
            transfer_program=TransferProgramCovenantAdapter(
                inner_puzzle=replace(covenant, parent_morpher=UnknownPuzzle(known_program=changed_morpher))  # type: ignore[arg-type]
            ),
        )
    else:
        mod, args = StandardBrickPuzzle().program.uncurry()
        changed_args = list(args.as_iter())
        changed_args[argument - 7] = Program.to(bytes32([9] * 32))
        changed = replace(
            puzzle.construction,
            inner_puzzle=RevocationLayer(
                inner_puzzle=ACS,
                hidden_puzzle=UnknownPuzzle(known_program=mod.curry(*changed_args)),  # type: ignore[arg-type]
            ),
        )
    assert changed.tree_hash != puzzle.tree_hash
    assert VerifiedCredentialInnerPuzzle.match(unknown_puzzle=UnknownPuzzle(known_program=changed.program)) is None
