from __future__ import annotations

import re
from typing import Literal
from unittest import mock

import pytest
from chia_rs import Coin, CoinSpend, G1Element, G2Element, PrivateKey
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint32, uint64

from chia._tests.clvm.test_puzzles import secret_exponent_for_index
from chia._tests.util.spend_sim import CostLogger, SimClient, SpendSim, sim_and_client
from chia.types.blockchain_format.program import Program, run
from chia.types.coin_spend import make_spend
from chia.types.mempool_inclusion_status import MempoolInclusionStatus
from chia.util.errors import Err
from chia.wallet.conditions import (
    AggSigMe,
    CreateCoin,
    CreateCoinAnnouncement,
    MessageParticipant,
    Remark,
    SendMessage,
    parse_conditions_non_consensus,
)
from chia.wallet.lineage_proof import LineageProof
from chia.wallet.plotnft_wallet.plotnft_drivers import (
    GetNextPlotNFTError,
    PlotNFT,
    PlotNFTInnerPuzzle,
    PoolConfig,
    PoolReward,
    UserConfig,
)
from chia.wallet.puzzles.custody.custody_architecture import (
    MemberHint,
    MofN,
    MofNMerkleTree,
    PuzzleWithRestrictions,
    UnknownMember,
)
from chia.wallet.puzzles.custody.member_puzzles import BLSWithTaprootMember
from chia.wallet.puzzles.p2_delegated_puzzle_or_hidden_puzzle import (
    DEFAULT_HIDDEN_PUZZLE_HASH,
    calculate_synthetic_secret_key,
)
from chia.wallet.puzzles.puzzle_drivers import (
    ACS_PH,
    ACSPuzzle,
    ACSSolution,
    DelegatedPuzzleAndSolution,
    NilPuzzle,
    NilSolution,
    P2Conditions,
    UnknownPuzzle,
)
from chia.wallet.puzzles.singleton_drivers import P2SingletonPuzzle, SingletonCorePuzzles, SingletonStruct
from chia.wallet.wallet_spend_bundle import WalletSpendBundle

user_sk = calculate_synthetic_secret_key(
    PrivateKey.from_bytes(
        secret_exponent_for_index(1).to_bytes(32, "big"),
    ),
    DEFAULT_HIDDEN_PUZZLE_HASH,
)
POOL_PUZZLE = Program.to("I'm a pool :)")
POOL_PUZZLE_HASH = POOL_PUZZLE.get_tree_hash()


def sign_spend(coin_spends: list[CoinSpend], additional_data: bytes32) -> G2Element:
    for spend in coin_spends:
        for condition in parse_conditions_non_consensus(
            run(spend.puzzle_reveal, spend.solution).as_iter(), abstractions=False
        ):
            if isinstance(condition, AggSigMe):
                return user_sk.sign(condition.msg + spend.coin.name() + additional_data)
    return G2Element()  # pragma: no cover


async def mint_plotnft(
    *, sim: SpendSim, sim_client: SimClient, desired_state: Literal["self_custody", "pooling", "waiting_room"]
) -> PlotNFT:
    await sim.farm_block(ACS_PH)

    fund_coin, _ = await sim_client.get_coin_records_by_puzzle_hash(ACS_PH, include_spent_coins=False)

    launch_result = PlotNFT.launch_plotnft(
        origin_coins=[fund_coin.coin],
        user_config=UserConfig(synthetic_pubkey=user_sk.get_g1()),
        pool_config=None
        if desired_state == "self_custody"
        else PoolConfig(pool_puzzle_hash=POOL_PUZZLE_HASH, heightlock=uint32(5), pool_memoization=Program.to(["pool"])),
        genesis_challenge=sim.defaults.GENESIS_CHALLENGE,
        hint=bytes32.zeros,
        exiting=desired_state == "waiting_room",
    )
    plotnft = launch_result.launched_singleton

    result = await sim_client.push_tx(
        WalletSpendBundle(
            [
                *launch_result.necessary_spends,
                make_spend(
                    coin=fund_coin.coin,
                    puzzle_reveal=ACSPuzzle().program,
                    solution=ACSSolution(conditions=launch_result.necessary_conditions).program,
                ),
            ],
            G2Element(),
        )
    )
    assert result == (MempoolInclusionStatus.SUCCESS, None)
    await sim.farm_block()

    # Test syncing from launcher
    assert (
        PlotNFT.get_next_from_coin_spend(
            coin_spend=launch_result.necessary_spends[1], genesis_challenge=sim.defaults.GENESIS_CHALLENGE
        )
        == plotnft
    )
    return plotnft


# PlotNFT goes from self custody -> pooling -> waiting_room -> self custody
@pytest.mark.anyio
async def test_plotnft_transitions(cost_logger: CostLogger) -> None:
    async with sim_and_client() as (sim, sim_client):
        plotnft = await mint_plotnft(sim=sim, sim_client=sim_client, desired_state="self_custody")

        with pytest.raises(ValueError, match=re.escape("Cannot exit to waiting room while self pooling.")):
            plotnft.exit_to_waiting_room(
                delegated_puzzle_and_solution=DelegatedPuzzleAndSolution(
                    puzzle=NilPuzzle(),
                    solution=NilSolution(),
                )
            )

        with pytest.raises(ValueError, match=re.escape("Cannot exit waiting room while self pooling.")):
            plotnft.exit_waiting_room(
                delegated_puzzle_and_solution=DelegatedPuzzleAndSolution(
                    puzzle=NilPuzzle(),
                    solution=NilSolution(),
                )
            )

        # Join a pool
        fee_hook = CreateCoinAnnouncement(msg=b"", coin_id=plotnft.coin.name())
        url_remark = Remark(rest=Program.to("url"))
        coin_spends = plotnft.join_pool(
            user_config=plotnft.inner_puzzle.user_config,
            pool_config=PoolConfig(
                pool_puzzle_hash=POOL_PUZZLE_HASH, heightlock=uint32(5), pool_memoization=Program.to(["pool"])
            ),
            extra_conditions=(fee_hook, url_remark),
        )
        fee_coin = next(iter(await sim_client.get_coin_records_by_puzzle_hash(ACS_PH, include_spent_coins=False))).coin
        result = await sim_client.push_tx(
            cost_logger.add_cost(
                "Self Custody -> Pooling",
                WalletSpendBundle(
                    [
                        *coin_spends,
                        make_spend(
                            fee_coin,
                            ACSPuzzle().program,
                            ACSSolution(conditions=[fee_hook.corresponding_assertion()]).program,
                        ),
                    ],
                    sign_spend(coin_spends, sim.defaults.AGG_SIG_ME_ADDITIONAL_DATA),
                ),
            )
        )
        assert result == (MempoolInclusionStatus.SUCCESS, None)
        await sim.farm_block()
        plotnft = PlotNFT.get_next_from_coin_spend(
            coin_spend=coin_spends[0], genesis_challenge=sim.defaults.GENESIS_CHALLENGE
        )
        assert plotnft.remarks == [url_remark]

        with pytest.raises(ValueError, match=re.escape("Cannot exit waiting room while not in it")):
            plotnft.exit_waiting_room(
                delegated_puzzle_and_solution=DelegatedPuzzleAndSolution(
                    puzzle=NilPuzzle(),
                    solution=NilSolution(),
                )
            )

        with pytest.raises(ValueError, match=re.escape("Cannot create a new user config for a pooling PlotNFT")):
            plotnft.new_user_config(user_config=plotnft.inner_puzzle.user_config, hint=bytes32.zeros)

        with pytest.raises(ValueError, match=re.escape("Cannot melt a pooling PlotNFT")):
            plotnft.melt()

        # Attempt to leave without waiting room
        quick_exit_dpuz_and_solution = DelegatedPuzzleAndSolution(
            puzzle=ACSPuzzle(),
            solution=ACSSolution(conditions=[CreateCoin(bytes32.zeros, uint64(1))]),
        )
        singing_info = plotnft.inner_puzzle.modify_delegated_puzzle_and_solution(quick_exit_dpuz_and_solution)
        coin_spends = plotnft.exit_to_waiting_room(quick_exit_dpuz_and_solution)
        result = await sim_client.push_tx(
            WalletSpendBundle(
                coin_spends,
                user_sk.sign(
                    singing_info.puzzle.tree_hash + plotnft.coin.name() + sim.defaults.AGG_SIG_ME_ADDITIONAL_DATA
                ),
            )
        )
        assert result == (MempoolInclusionStatus.FAILED, Err.GENERATOR_RUNTIME_ERROR)

        # # Attempt to make a message while leaving
        message_dpuz_and_solution = DelegatedPuzzleAndSolution(
            puzzle=ACSPuzzle(),
            solution=ACSSolution(
                conditions=[
                    plotnft.inner_puzzle.exit_to_waiting_room_condition,
                    SendMessage(
                        bytes32.zeros,
                        sender=MessageParticipant(parent_id_committed=bytes32.zeros),
                        receiver=MessageParticipant(parent_id_committed=bytes32.zeros),
                    ),
                ]
            ),
        )
        singing_info = plotnft.inner_puzzle.modify_delegated_puzzle_and_solution(message_dpuz_and_solution)
        coin_spends = plotnft.exit_to_waiting_room(message_dpuz_and_solution)
        result = await sim_client.push_tx(
            WalletSpendBundle(
                coin_spends,
                user_sk.sign(
                    singing_info.puzzle.tree_hash + plotnft.coin.name() + sim.defaults.AGG_SIG_ME_ADDITIONAL_DATA
                ),
            )
        )
        assert result == (MempoolInclusionStatus.FAILED, Err.GENERATOR_RUNTIME_ERROR)

        # Leave honestly
        honest_exit_dpuz_and_solution = DelegatedPuzzleAndSolution(
            puzzle=ACSPuzzle(),
            solution=ACSSolution(conditions=[plotnft.inner_puzzle.exit_to_waiting_room_condition]),
        )
        singing_info = plotnft.inner_puzzle.modify_delegated_puzzle_and_solution(honest_exit_dpuz_and_solution)
        coin_spends = plotnft.exit_to_waiting_room(honest_exit_dpuz_and_solution)
        result = await sim_client.push_tx(
            cost_logger.add_cost(
                "Pooling -> Waiting Room",
                WalletSpendBundle(
                    coin_spends,
                    user_sk.sign(
                        singing_info.puzzle.tree_hash + plotnft.coin.name() + sim.defaults.AGG_SIG_ME_ADDITIONAL_DATA
                    ),
                ),
            )
        )
        assert result == (MempoolInclusionStatus.SUCCESS, None)
        await sim.farm_block()
        plotnft = PlotNFT.get_next_from_coin_spend(
            coin_spend=coin_spends[0], previous_plotnft_puzzle=plotnft.inner_puzzle
        )

        with pytest.raises(ValueError, match=re.escape("Already exiting to waiting room, cannot exit again")):
            plotnft.exit_to_waiting_room(
                delegated_puzzle_and_solution=DelegatedPuzzleAndSolution(
                    puzzle=NilPuzzle(),
                    solution=NilSolution(),
                )
            )

        # Return to self-pooling
        exit_dpuz_and_solution = DelegatedPuzzleAndSolution(
            puzzle=ACSPuzzle(),
            solution=ACSSolution(conditions=list(plotnft.inner_puzzle.exit_from_waiting_room_conditions)),
        )
        singing_info = plotnft.inner_puzzle.modify_delegated_puzzle_and_solution(exit_dpuz_and_solution)
        coin_spends = plotnft.exit_waiting_room(exit_dpuz_and_solution)
        timelocked_spend = WalletSpendBundle(
            coin_spends,
            user_sk.sign(singing_info.puzzle.tree_hash + plotnft.coin.name() + sim.defaults.AGG_SIG_ME_ADDITIONAL_DATA),
        )
        result = await sim_client.push_tx(timelocked_spend)
        assert result == (MempoolInclusionStatus.PENDING, Err.ASSERT_HEIGHT_RELATIVE_FAILED)
        for _ in range(plotnft.inner_puzzle.guaranteed_pool_config.heightlock):
            await sim.farm_block()
        result = await sim_client.push_tx(cost_logger.add_cost("Waiting Room -> Self Custody", timelocked_spend))
        assert result == (MempoolInclusionStatus.SUCCESS, None)
        await sim.farm_block()

        # Check that it's there
        plotnft = PlotNFT.get_next_from_coin_spend(
            coin_spend=coin_spends[0], previous_plotnft_puzzle=plotnft.inner_puzzle
        )
        assert await sim_client.get_coin_record_by_name(plotnft.coin.name()) is not None


async def mint_reward(sim: SpendSim, sim_client: SimClient, singleton_id: bytes32) -> PoolReward:
    reward_puzzle = P2SingletonPuzzle(singleton_id=singleton_id)
    await sim.farm_block(reward_puzzle.tree_hash)
    coin_1, coin_2 = await sim_client.get_coin_records_by_puzzle_hash(reward_puzzle.tree_hash)
    return PoolReward(
        coin=coin_1.coin if coin_1.coin.amount > coin_2.coin.amount else coin_2.coin,
        singleton_id=singleton_id,
    )


# PlotNFT claims pooling rewards while self custody
@pytest.mark.anyio
async def test_plotnft_self_custody_claim(cost_logger: CostLogger) -> None:
    async with sim_and_client() as (sim, sim_client):
        plotnft = await mint_plotnft(sim=sim, sim_client=sim_client, desired_state="self_custody")
        reward = await mint_reward(sim=sim, sim_client=sim_client, singleton_id=plotnft.singleton_struct.launcher_id)

        with pytest.raises(
            ValueError, match=re.escape("Cannot forward pool reward while self pooling. Try `claim_pool_rewards`")
        ):
            plotnft.forward_pool_reward(reward=reward)

        with pytest.raises(
            ValueError,
            match=re.escape("Number of rewards and delegated puzzles and solutions must match"),
        ):
            plotnft.claim_pool_rewards(rewards_to_claim=[reward], reward_delegated_puzzles_and_solutions=[])

        reward_dpuz_and_sol = DelegatedPuzzleAndSolution(
            puzzle=ACSPuzzle(),
            solution=ACSSolution(conditions=[CreateCoin(bytes32.zeros, uint64(1))]),
        )
        coin_spends = plotnft.claim_pool_rewards(
            rewards_to_claim=[reward], reward_delegated_puzzles_and_solutions=[reward_dpuz_and_sol]
        )
        result = await sim_client.push_tx(
            cost_logger.add_cost(
                "Claim Pool Reward",
                WalletSpendBundle(
                    coin_spends,
                    sign_spend(coin_spends, sim.defaults.AGG_SIG_ME_ADDITIONAL_DATA),
                ),
            )
        )
        assert result == (MempoolInclusionStatus.SUCCESS, None)
        await sim.farm_block()

        # Make sure the pooling reward did what it was supposed to
        assert len(await sim_client.get_coin_records_by_puzzle_hash(bytes32.zeros)) == 1

        # Make sure we can find the plotnft
        plotnft = PlotNFT.get_next_from_coin_spend(
            coin_spend=coin_spends[0], previous_plotnft_puzzle=plotnft.inner_puzzle
        )


# PlotNFT claims pooling rewards while pooling
@pytest.mark.parametrize("desired_state", ["waiting_room", "pooling"])
@pytest.mark.anyio
async def test_plotnft_pooling_claim(
    cost_logger: CostLogger, desired_state: Literal["waiting_room", "pooling"]
) -> None:
    async with sim_and_client() as (sim, sim_client):
        plotnft = await mint_plotnft(sim=sim, sim_client=sim_client, desired_state=desired_state)
        reward = await mint_reward(sim=sim, sim_client=sim_client, singleton_id=plotnft.singleton_struct.launcher_id)

        with pytest.raises(
            ValueError,
            match=re.escape("Cannot claim rewards while pooling. If you're a pool, try `forward_pool_rewards`"),
        ):
            plotnft.claim_pool_rewards(
                rewards_to_claim=[reward],
                reward_delegated_puzzles_and_solutions=[
                    DelegatedPuzzleAndSolution(
                        puzzle=NilPuzzle(),
                        solution=NilSolution(),
                    )
                ],
            )

        coin_spends = plotnft.forward_pool_reward(reward=reward)
        result = await sim_client.push_tx(
            cost_logger.add_cost(
                f"Forward Pool Reward ({desired_state})",
                WalletSpendBundle(
                    coin_spends,
                    G2Element(),
                ),
            )
        )
        assert result == (MempoolInclusionStatus.SUCCESS, None)
        await sim.farm_block()

        # Make sure the pooling reward did what it was supposed to
        assert (
            len(
                await sim_client.get_coin_records_by_puzzle_hash(
                    plotnft.inner_puzzle.guaranteed_pool_config.pool_puzzle_hash
                )
            )
            == 1
        )

        # Make sure we can find the plotnft
        plotnft = PlotNFT.get_next_from_coin_spend(
            coin_spend=coin_spends[0], previous_plotnft_puzzle=plotnft.inner_puzzle
        )


def test_plotnft_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(
        ValueError, match=re.escape("Cannot initialize a PlotNFTPuzzle with an empty pool config and exiting=True")
    ):
        PlotNFTInnerPuzzle(
            self_launcher_id=bytes32.zeros,
            genesis_challenge=bytes32.zeros,
            user_config=UserConfig(synthetic_pubkey=user_sk.get_g1()),
            exiting=True,
        )

    with pytest.raises(
        ValueError, match=re.escape("Trying to initialize a pooling PlotNFT without required information")
    ):
        PlotNFTInnerPuzzle(
            user_config=UserConfig(synthetic_pubkey=user_sk.get_g1()),
            pool_config=PoolConfig(
                pool_puzzle_hash=POOL_PUZZLE_HASH, heightlock=uint32(5), pool_memoization=Program.to(["pool"])
            ),
        )

    self_custody_inner = PlotNFTInnerPuzzle(
        user_config=UserConfig(synthetic_pubkey=user_sk.get_g1()),
        exiting=False,
    )
    with pytest.raises(ValueError, match=re.escape("Launcher ID is not present because PlotNFT is not pooling")):
        _ = self_custody_inner.launcher_id

    matched_self_custody = PlotNFTInnerPuzzle.match(
        unknown_puzzle=UnknownPuzzle(known_program=self_custody_inner.program)
    )
    # PuzzleWithRestrictions.match currently does not round-trip these puzzles
    assert matched_self_custody is None
    assert PlotNFTInnerPuzzle.match(unknown_puzzle=UnknownPuzzle(known_program=NilPuzzle().program)) is None

    pooling_inner = PlotNFTInnerPuzzle(
        self_launcher_id=bytes32.zeros,
        genesis_challenge=bytes32.zeros,
        user_config=UserConfig(synthetic_pubkey=user_sk.get_g1()),
        pool_config=PoolConfig(
            pool_puzzle_hash=POOL_PUZZLE_HASH, heightlock=uint32(5), pool_memoization=Program.to(["pool"])
        ),
        exiting=False,
    )

    # Force match success / NotImplemented paths via mocked PuzzleWithRestrictions.match

    bls_member: BLSWithTaprootMember[None] = BLSWithTaprootMember(synthetic_key=user_sk.get_g1())
    bls_pwr = PuzzleWithRestrictions(nonce=0, restrictions=[], member=bls_member)
    with mock.patch.object(PuzzleWithRestrictions, "match", return_value=bls_pwr):
        matched_bls = PlotNFTInnerPuzzle.match(unknown_puzzle=UnknownPuzzle(known_program=Program.to(1)))
        assert matched_bls is not None
        assert matched_bls.user_config.synthetic_pubkey == user_sk.get_g1()

    member_a = PuzzleWithRestrictions(nonce=0, restrictions=[], member=bls_member, _top_level=False)
    member_b = PuzzleWithRestrictions(
        nonce=0, restrictions=[], member=pooling_inner.fixed_puzzle_member, _top_level=False
    )
    mofn_two = MofN(m=2, merkle_tree=MofNMerkleTree(nodes=[member_a, member_b]))
    mofn_one = MofN(m=1, merkle_tree=MofNMerkleTree(nodes=[member_a]))
    mofn_two_pwr = PuzzleWithRestrictions(nonce=0, restrictions=[], member=mofn_two)
    mofn_one_pwr = PuzzleWithRestrictions(nonce=0, restrictions=[], member=mofn_one)
    unknown_member_pwr = PuzzleWithRestrictions(
        nonce=0,
        restrictions=[],
        member=UnknownMember(puzzle_hint=MemberHint(puzhash=bytes32.zeros, memo=None)),
    )
    with mock.patch.object(PuzzleWithRestrictions, "match", return_value=mofn_two_pwr):
        with pytest.raises(NotImplementedError, match="Currently unimplemented"):
            PlotNFTInnerPuzzle.match(unknown_puzzle=UnknownPuzzle(known_program=Program.to(1)))

    with mock.patch.object(PuzzleWithRestrictions, "match", return_value=mofn_one_pwr):
        assert PlotNFTInnerPuzzle.match(unknown_puzzle=UnknownPuzzle(known_program=Program.to(1))) is None

    with mock.patch.object(PuzzleWithRestrictions, "match", return_value=unknown_member_pwr):
        assert PlotNFTInnerPuzzle.match(unknown_puzzle=UnknownPuzzle(known_program=Program.to(1))) is None

    # When the member is an UnknownPuzzle (program reveal present), resolve BLS / MofN via .match()
    unknown_bls_pwr = mock.Mock(spec=PuzzleWithRestrictions)
    unknown_bls_pwr.member = UnknownPuzzle(known_program=bls_member.program)
    with mock.patch.object(PuzzleWithRestrictions, "match", return_value=unknown_bls_pwr):
        matched_bls_from_unknown = PlotNFTInnerPuzzle.match(unknown_puzzle=UnknownPuzzle(known_program=Program.to(1)))
        assert matched_bls_from_unknown is not None
        assert matched_bls_from_unknown.user_config.synthetic_pubkey == user_sk.get_g1()

    unknown_unresolved_pwr = mock.Mock(spec=PuzzleWithRestrictions)
    unknown_unresolved_pwr.member = UnknownPuzzle(known_program=Program.to(1))
    with mock.patch.object(PuzzleWithRestrictions, "match", return_value=unknown_unresolved_pwr):
        assert PlotNFTInnerPuzzle.match(unknown_puzzle=UnknownPuzzle(known_program=Program.to(1))) is None

    with (
        mock.patch.object(PuzzleWithRestrictions, "match", return_value=unknown_unresolved_pwr),
        mock.patch.object(MofN, "match", return_value=mofn_one),
    ):
        assert PlotNFTInnerPuzzle.match(unknown_puzzle=UnknownPuzzle(known_program=Program.to(1))) is None

    with (
        mock.patch.object(PuzzleWithRestrictions, "match", return_value=unknown_unresolved_pwr),
        mock.patch.object(MofN, "match", return_value=mofn_two),
    ):
        with pytest.raises(NotImplementedError, match="Currently unimplemented"):
            PlotNFTInnerPuzzle.match(unknown_puzzle=UnknownPuzzle(known_program=Program.to(1)))

    pooling_plotnft = PlotNFT(
        coin=Coin(bytes32.zeros, pooling_inner.tree_hash, uint64(1)),
        lineage_proof=LineageProof(),
        launcher_id=bytes32.zeros,
        inner_puzzle=pooling_inner,
    )
    with pytest.raises(ValueError, match=re.escape("Cannot create a new user config for a pooling PlotNFT")):
        pooling_plotnft.new_user_config(user_config=pooling_inner.user_config, hint=bytes32.zeros)
    with pytest.raises(ValueError, match=re.escape("Cannot melt a pooling PlotNFT")):
        pooling_plotnft.melt()

    with pytest.raises(ValueError, match=re.escape("Plot NFT is not pooling, cannot retrieve pool config")):
        PlotNFTInnerPuzzle(
            self_launcher_id=bytes32.zeros,
            genesis_challenge=bytes32.zeros,
            user_config=UserConfig(synthetic_pubkey=user_sk.get_g1()),
            exiting=False,
        ).guaranteed_pool_config

    default_coin = Coin(bytes32.zeros, bytes32.zeros, uint64(0))

    with pytest.raises(
        GetNextPlotNFTError, match=re.escape("Either genesis_challenge or previous_plotnft_puzzle must be provided")
    ):
        PlotNFT.get_next_from_coin_spend(
            coin_spend=make_spend(default_coin, NilPuzzle().program, NilSolution().program)
        )

    with pytest.raises(GetNextPlotNFTError, match=re.escape("Invalid singleton mod for next PlotNFT")):
        PlotNFT.get_next_from_coin_spend(
            coin_spend=make_spend(default_coin, NilPuzzle().program, NilSolution().program),
            genesis_challenge=bytes32.zeros,
        )

    with pytest.raises(GetNextPlotNFTError, match=re.escape("Invalid singleton launcher for next PlotNFT")):
        with monkeypatch.context() as m:
            m.setattr(
                SingletonStruct,
                "singleton_puzzles",
                SingletonCorePuzzles(
                    singleton_launcher=Program.to("not the launcher"), singleton_launcher_hash_pre_computed=None
                ),
            )
            puzzle = Program.to(SingletonStruct.singleton_puzzles.singleton_mod).curry(
                SingletonStruct(launcher_id=bytes32.zeros).to_program()
            )
        PlotNFT.get_next_from_coin_spend(
            coin_spend=make_spend(
                default_coin,
                puzzle,
                NilSolution().program,
            ),
            genesis_challenge=bytes32.zeros,
        )

    def wrap_inner_puz(inner_puz: Program) -> UnknownPuzzle:
        return UnknownPuzzle(
            known_program=SingletonStruct.singleton_puzzles.singleton_mod.curry(
                SingletonStruct(launcher_id=bytes32.zeros).program, inner_puz
            )
        )

    FAUX_SPEND = make_spend(default_coin, NilPuzzle().program, Program.to([None, None, None]))

    with pytest.raises(GetNextPlotNFTError, match=re.escape("PlotNFTs must make exactly one new coin")):
        PlotNFT.get_next_from_coin_spend(
            coin_spend=FAUX_SPEND,
            pre_uncurry=wrap_inner_puz(
                P2Conditions(
                    conditions=[
                        CreateCoin(puzzle_hash=bytes32.zeros, amount=uint64(1)),
                        CreateCoin(puzzle_hash=bytes32.zeros, amount=uint64(2)),
                    ]
                ).program
            ),
            genesis_challenge=bytes32.zeros,
        )

    with pytest.raises(GetNextPlotNFTError, match=re.escape("Invalid memoization of PlotNFT")):
        PlotNFT.get_next_from_coin_spend(
            coin_spend=FAUX_SPEND,
            pre_uncurry=wrap_inner_puz(
                P2Conditions(conditions=[CreateCoin(puzzle_hash=bytes32.zeros, amount=uint64(1))]).program
            ),
            genesis_challenge=bytes32.zeros,
        )

    with pytest.raises(GetNextPlotNFTError, match=re.escape("Invalid memoization of PlotNFT")):
        PlotNFT.get_next_from_coin_spend(
            coin_spend=FAUX_SPEND,
            pre_uncurry=wrap_inner_puz(
                P2Conditions(
                    conditions=[
                        CreateCoin(
                            puzzle_hash=bytes32.zeros,
                            amount=uint64(1),
                            memo_blob=Program.to(
                                (
                                    bytes32.zeros,
                                    ("not the namespace", [None, [[None, bytes32.zeros, None]], None, None]),
                                )
                            ),
                        )
                    ]
                ).program
            ),
            genesis_challenge=bytes32.zeros,
        )

    with pytest.raises(GetNextPlotNFTError, match=re.escape("Invalid memoization of PlotNFT")):
        PlotNFT.get_next_from_coin_spend(
            coin_spend=FAUX_SPEND,
            pre_uncurry=wrap_inner_puz(
                P2Conditions(
                    conditions=[
                        CreateCoin(
                            puzzle_hash=bytes32.zeros,
                            amount=uint64(1),
                            memo_blob=Program.to(
                                (
                                    bytes32.zeros,
                                    (
                                        PuzzleWithRestrictions.spec_namespace,
                                        [None, [[None, bytes32.zeros, None]], None, [bytes32.zeros, None]],
                                    ),
                                )
                            ),
                        )
                    ]
                ).program
            ),
            genesis_challenge=bytes32.zeros,
        )

    with pytest.raises(GetNextPlotNFTError, match=re.escape("Invalid memoization of PlotNFT")):
        PlotNFT.get_next_from_coin_spend(
            coin_spend=FAUX_SPEND,
            pre_uncurry=wrap_inner_puz(
                P2Conditions(
                    conditions=[
                        CreateCoin(
                            puzzle_hash=bytes32.zeros,
                            amount=uint64(1),
                            memo_blob=Program.to(
                                (
                                    bytes32.zeros,
                                    (
                                        PuzzleWithRestrictions.spec_namespace,
                                        [
                                            None,
                                            [[None, bytes32.zeros, None]],
                                            None,
                                            [bytes32.zeros, None],
                                            [G1Element()],
                                        ],
                                    ),
                                )
                            ),
                        )
                    ]
                ).program
            ),
            genesis_challenge=bytes32.zeros,
        )


def test_singleton_constructs() -> None:
    assert (
        SingletonCorePuzzles(singleton_mod_hash_pre_computed=None).singleton_mod_hash
        == SingletonCorePuzzles().singleton_mod_hash
    )
    assert (
        SingletonCorePuzzles(singleton_launcher_hash_pre_computed=None).singleton_launcher_hash
        == SingletonCorePuzzles().singleton_launcher_hash
    )
