from __future__ import annotations

import pytest
from chia_rs import G2Element
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint64

from chia._tests.util.spend_sim import CostLogger, SimClient, SpendSim, sim_and_client
from chia.types.blockchain_format.coin import Coin
from chia.types.blockchain_format.program import Program
from chia.types.coin_spend import make_spend
from chia.types.mempool_inclusion_status import MempoolInclusionStatus
from chia.wallet.cat_wallet.cat_utils import (
    CAT,
    CATPuzzle,
    SpendableCAT,
    TAILCondition,
    unsigned_spend_bundle_for_spendable_cats,
)
from chia.wallet.conditions import AssertPuzzleAnnouncement, Condition, ConditionValidTimes, CreateCoin
from chia.wallet.lineage_proof import LineageProof
from chia.wallet.outer_puzzles import AssetType
from chia.wallet.puzzle_drivers import PuzzleInfo
from chia.wallet.puzzles.puzzle_drivers import ACSPuzzle, ACSSolution, NilSolution, UnknownPuzzle
from chia.wallet.trading.offer import OFFER_MOD, NotarizedPayment, Offer, arbitrage_from_amounts
from chia.wallet.vc_wallet.cr_cat_drivers import ProofsChecker
from chia.wallet.wallet_spend_bundle import WalletSpendBundle

acs = Program.to(1)
acs_ph = acs.get_tree_hash()


# Some methods mapping strings to CATs
def str_to_tail(tail_str: str) -> Program:
    return Program.to([3, [], [1, tail_str], []])


def str_to_tail_hash(tail_str: str) -> bytes32:
    return str_to_tail(tail_str).get_tree_hash()


# This method takes a dictionary of strings mapping to amounts and generates the appropriate CAT/XCH coins
async def generate_coins(
    sim: SpendSim, sim_client: SimClient, requested_coins: dict[str | None, list[int]]
) -> dict[str | None, list[Coin]]:
    await sim.farm_block(acs_ph)
    parent_coin = next(cr.coin for cr in await sim_client.get_coin_records_by_puzzle_hash(acs_ph))

    # We need to gather a list of initial coins to create as well as spends that do the eve spend for every CAT
    payments = []
    cat_bundles = []
    for tail_str, amounts in requested_coins.items():
        for amount in amounts:
            if tail_str:
                tail = str_to_tail(tail_str)  # Making a fake but unique TAIL
                tail_hash = tail.get_tree_hash()
                cat_puzzle = CATPuzzle(tail_hash=tail_hash, inner_puzzle=UnknownPuzzle(known_program=acs)).program
                cat_puzzle_hash = cat_puzzle.get_tree_hash()
                payments.append(CreateCoin(cat_puzzle_hash, uint64(amount)))
                cat_bundles.append(
                    unsigned_spend_bundle_for_spendable_cats(
                        [
                            SpendableCAT(
                                cat=CAT(
                                    coin=Coin(parent_coin.name(), cat_puzzle_hash, uint64(amount)),
                                    tail_hash=tail_hash,
                                    lineage_proof=LineageProof(),
                                    inner_puzzle=ACSPuzzle(),
                                ),
                                inner_solution=ACSSolution(
                                    conditions=[
                                        CreateCoin(puzzle_hash=acs_ph, amount=uint64(amount)),
                                        TAILCondition(puzzle=UnknownPuzzle(known_program=tail), solution=NilSolution()),
                                    ]
                                ),
                            )
                        ],
                    )
                )
            else:
                payments.append(CreateCoin(acs_ph, uint64(amount)))

    # This bundle creates all of the initial coins
    parent_bundle = WalletSpendBundle(
        [
            make_spend(
                parent_coin,
                acs,
                ACSSolution(conditions=[CreateCoin(p.puzzle_hash, uint64(p.amount)) for p in payments]).program,
            )
        ],
        G2Element(),
    )

    # Then we aggregate it with all of the eve spends
    await sim_client.push_tx(WalletSpendBundle.aggregate([parent_bundle, *cat_bundles]))
    await sim.farm_block()

    # Search for all of the coins and put them into a dictionary
    coin_dict: dict[str | None, list[Coin]] = {}
    for tail_str, _ in requested_coins.items():
        if tail_str:
            tail_hash = str_to_tail_hash(tail_str)
            cat_ph = CATPuzzle(
                tail_hash=tail_hash, inner_puzzle=UnknownPuzzle(known_program=acs)
            ).program.get_tree_hash()
            coin_dict[tail_str] = [
                cr.coin for cr in await sim_client.get_coin_records_by_puzzle_hash(cat_ph, include_spent_coins=False)
            ]
        else:
            coin_dict[None] = list(
                filter(
                    lambda c: c.amount < 250000000000,
                    [
                        cr.coin
                        for cr in await sim_client.get_coin_records_by_puzzle_hash(acs_ph, include_spent_coins=False)
                    ],
                )
            )

    return coin_dict


# `generate_secure_bundle` simulates a wallet's `generate_signed_transaction`
# but doesn't bother with non-offer announcements
def generate_secure_bundle(
    selected_coins: list[Coin],
    announcements: list[AssertPuzzleAnnouncement],
    offered_amount: uint64,
    tail_str: str | None = None,
) -> WalletSpendBundle:
    selected_coin_amount = sum(c.amount for c in selected_coins)
    non_primaries = [] if len(selected_coins) < 2 else selected_coins[1:]
    inner_solution: list[Condition] = [
        CreateCoin(puzzle_hash=Offer.ph(), amount=offered_amount),  # Offered coin
        CreateCoin(puzzle_hash=acs_ph, amount=uint64(selected_coin_amount - offered_amount)),  # Change
        *announcements,
    ]

    if tail_str is None:
        bundle = WalletSpendBundle(
            [
                make_spend(
                    selected_coins[0],
                    acs,
                    ACSSolution(conditions=inner_solution).program,
                ),
                *[make_spend(c, acs, Program.to([])) for c in non_primaries],
            ],
            G2Element(),
        )
    else:
        spendable_cats = [
            SpendableCAT(
                cat=CAT(
                    coin=c,
                    tail_hash=str_to_tail_hash(tail_str),
                    inner_puzzle=ACSPuzzle(),
                    lineage_proof=LineageProof(),
                ),
                inner_solution=ACSSolution(
                    conditions=[
                        TAILCondition(
                            puzzle=UnknownPuzzle(known_program=str_to_tail(tail_str)), solution=NilSolution()
                        ),
                        *(inner_solution if c == selected_coins[0] else []),
                    ]
                ),
            )
            for c in selected_coins
        ]
        bundle = unsigned_spend_bundle_for_spendable_cats(spendable_cats)

    return bundle


@pytest.mark.anyio()
async def test_complex_offer(cost_logger: CostLogger) -> None:
    async with sim_and_client() as (sim, sim_client):
        coins_needed = {None: [500, 400, 300], "red": [250, 100], "blue": [3000]}
        all_coins = await generate_coins(sim, sim_client, coins_needed)
        chia_coins = all_coins[None]
        red_coins = all_coins["red"]
        blue_coins = all_coins["blue"]

        driver_dict = {
            str_to_tail_hash("red"): PuzzleInfo(
                {"type": AssetType.CAT.value, "tail": "0x" + str_to_tail_hash("red").hex()}
            ),
            str_to_tail_hash("blue"): PuzzleInfo(
                {"type": AssetType.CAT.value, "tail": "0x" + str_to_tail_hash("blue").hex()}
            ),
        }
        driver_dict_as_summary = {key.hex(): value for key, value in driver_dict.items()}

        # Create an XCH Offer for RED
        chia_requested_payments: dict[bytes32 | None, list[CreateCoin]] = {
            str_to_tail_hash("red"): [
                CreateCoin(acs_ph, uint64(100), [b"memo"]),
                CreateCoin(acs_ph, uint64(200), [b"memo"]),
            ]
        }
        chia_notarized_payments = Offer.notarize_payments(chia_requested_payments, chia_coins)
        chia_announcements = Offer.calculate_announcements(chia_notarized_payments, driver_dict)
        chia_secured_bundle = generate_secure_bundle(chia_coins, chia_announcements, uint64(1000))
        chia_offer = Offer(chia_notarized_payments, chia_secured_bundle, driver_dict)
        assert not chia_offer.is_valid()

        # Create a RED Offer for XCH
        red_coins_1 = red_coins[0:1]
        red_coins_2 = red_coins[1:]
        red_requested_payments: dict[bytes32 | None, list[CreateCoin]] = {
            None: [CreateCoin(acs_ph, uint64(300), [b"red memo"]), CreateCoin(acs_ph, uint64(350), [b"red memo"])]
        }
        red_notarized_payments = Offer.notarize_payments(red_requested_payments, red_coins_1)
        red_announcements = Offer.calculate_announcements(red_notarized_payments, driver_dict)
        red_secured_bundle = generate_secure_bundle(
            red_coins_1, red_announcements, uint64(sum(c.amount for c in red_coins_1)), tail_str="red"
        )
        red_offer = Offer(red_notarized_payments, red_secured_bundle, driver_dict)
        assert not red_offer.is_valid()

        red_requested_payments_2: dict[bytes32 | None, list[CreateCoin]] = {
            None: [CreateCoin(acs_ph, uint64(50), [b"red memo"])]
        }
        red_notarized_payments_2 = Offer.notarize_payments(red_requested_payments_2, red_coins_2)
        red_announcements_2 = Offer.calculate_announcements(red_notarized_payments_2, driver_dict)
        red_secured_bundle_2 = generate_secure_bundle(
            red_coins_2, red_announcements_2, uint64(sum(c.amount for c in red_coins_2)), tail_str="red"
        )
        red_offer_2 = Offer(red_notarized_payments_2, red_secured_bundle_2, driver_dict)
        assert not red_offer_2.is_valid()

        # Test aggregation of offers
        new_offer = Offer.aggregate([chia_offer, red_offer, red_offer_2])
        assert new_offer.get_offered_amounts() == {None: 1000, str_to_tail_hash("red"): 350}
        assert new_offer.get_requested_amounts() == {None: 700, str_to_tail_hash("red"): 300}
        assert new_offer.is_valid()

        # Create yet another offer of BLUE for XCH and RED
        blue_requested_payments: dict[bytes32 | None, list[CreateCoin]] = {
            None: [CreateCoin(acs_ph, uint64(200), [b"blue memo"])],
            str_to_tail_hash("red"): [CreateCoin(acs_ph, uint64(50), [b"blue memo"])],
        }
        blue_notarized_payments = Offer.notarize_payments(blue_requested_payments, blue_coins)
        blue_announcements = Offer.calculate_announcements(blue_notarized_payments, driver_dict)
        blue_secured_bundle = generate_secure_bundle(blue_coins, blue_announcements, uint64(2000), tail_str="blue")
        blue_offer = Offer(blue_notarized_payments, blue_secured_bundle, driver_dict)
        assert not blue_offer.is_valid()

        # Test a re-aggregation
        new_offer = Offer.aggregate([new_offer, blue_offer])
        assert new_offer.get_offered_amounts() == {
            None: 1000,
            str_to_tail_hash("red"): 350,
            str_to_tail_hash("blue"): 2000,
        }
        assert new_offer.get_requested_amounts() == {None: 900, str_to_tail_hash("red"): 350}
        assert new_offer.summary() == (
            {"xch": "1000", str_to_tail_hash("red").hex(): "350", str_to_tail_hash("blue").hex(): "2000"},
            {"xch": "900", str_to_tail_hash("red").hex(): "350"},
            driver_dict_as_summary,
            ConditionValidTimes(),
        )
        assert new_offer.get_pending_amounts() == {
            "xch": 1200,
            str_to_tail_hash("red").hex(): 350,
            str_to_tail_hash("blue").hex(): 3000,
        }
        assert new_offer.is_valid()

        # Test preventing TAIL from running during exchange
        blue_cat_puz = CATPuzzle(
            tail_hash=str_to_tail_hash("blue"), inner_puzzle=UnknownPuzzle(known_program=OFFER_MOD)
        ).program
        random_hash = bytes32.zeros
        blue_spend = make_spend(
            Coin(random_hash, blue_cat_puz.get_tree_hash(), uint64(0)),
            blue_cat_puz,
            Program.to([[random_hash, [random_hash, 200, ["hey there"]]]]),
        )
        new_spends_list = [blue_spend, *new_offer.to_spend_bundle().coin_spends]
        tail_offer = Offer.from_spend_bundle(WalletSpendBundle(new_spends_list, G2Element()))
        valid_spend = tail_offer.to_valid_spend(random_hash)
        real_blue_spend = next(spend for spend in valid_spend.coin_spends if b"hey there" in bytes(spend))
        real_blue_spend_replaced = real_blue_spend.replace(
            solution=Program.from_serialized(real_blue_spend.solution)
            .replace(ffrfrf=Program.to(-113), ffrfrr=Program.to([str_to_tail("blue"), []]))
            .to_serialized(),
        )
        valid_spend = WalletSpendBundle(
            [real_blue_spend_replaced, *[spend for spend in valid_spend.coin_spends if spend != real_blue_spend]],
            G2Element(),
        )
        with pytest.raises(ValueError, match="clvm raise"):
            valid_spend.additions()

        # Test (de)serialization
        assert Offer.from_bytes(bytes(new_offer)) == new_offer

        # Test compression
        assert Offer.from_compressed(new_offer.compress()) == new_offer

        # Make sure we can actually spend the offer once it's valid
        arbitrage_ph = Program.to([3, [], [], 1]).get_tree_hash()
        offer_bundle = new_offer.to_valid_spend(arbitrage_ph)

        result = await sim_client.push_tx(cost_logger.add_cost("Complex Offer", offer_bundle))
        assert result == (MempoolInclusionStatus.SUCCESS, None)
        await sim.farm_block()


@pytest.mark.anyio()
async def test_concatenated_offers_that_net_out(cost_logger: CostLogger) -> None:
    """
    Offers combined outside the reference wallet (Sage's `combine_offers`, routing services that
    hand out a set of offers to take together) are concatenated spend bundles. Each maker's offer
    brings its own requested-payment placeholder spends, so two makers asking for the same asset
    leave two placeholders for it. Here the three offers net out: taken together they ask the
    taker for nothing, and leave XCH and RED over.
    """
    async with sim_and_client() as (sim, sim_client):
        all_coins = await generate_coins(sim, sim_client, {None: [1000], "red": [60, 70]})
        red = str_to_tail_hash("red")
        driver_dict = {red: PuzzleInfo({"type": AssetType.CAT.value, "tail": "0x" + red.hex()})}

        def make_offer(
            coins: list[Coin],
            requested: dict[bytes32 | None, list[CreateCoin]],
            offered_amount: int,
            tail_str: str | None = None,
        ) -> Offer:
            notarized_payments = Offer.notarize_payments(requested, coins)
            announcements = Offer.calculate_announcements(notarized_payments, driver_dict)
            bundle = generate_secure_bundle(coins, announcements, uint64(offered_amount), tail_str=tail_str)
            return Offer(notarized_payments, bundle, driver_dict)

        # Alice sells 1000 mojos for 100 RED
        alice = make_offer(all_coins[None], {red: [CreateCoin(acs_ph, uint64(100), [b"alice"])]}, 1000)
        # Bob sells 60 RED for 400 mojos, and Carol 70 RED for 500
        bob = make_offer(
            [c for c in all_coins["red"] if c.amount == 60],
            {None: [CreateCoin(acs_ph, uint64(400), [b"bob"])]},
            60,
            tail_str="red",
        )
        carol = make_offer(
            [c for c in all_coins["red"] if c.amount == 70],
            {None: [CreateCoin(acs_ph, uint64(500), [b"carol"])]},
            70,
            tail_str="red",
        )

        # Combine them by concatenation, as Sage and offer routers do
        combined_bundle = WalletSpendBundle.aggregate(
            [alice.to_spend_bundle(), bob.to_spend_bundle(), carol.to_spend_bundle()]
        )
        combined = Offer.from_bech32(Offer.from_bytes(bytes(combined_bundle)).to_bech32())

        assert combined.get_offered_amounts() == {None: 1000, red: 130}
        assert combined.get_requested_amounts() == {None: 900, red: 100}
        assert combined.arbitrage() == {None: 100, red: 30}
        # The wallet SDK computed that, and agrees with the wallet's own reading of the coins
        assert combined.sdk_offer() is not None
        assert combined.arbitrage() == arbitrage_from_amounts(
            combined.get_offered_amounts(), combined.get_requested_amounts()
        )
        assert [p.memos for p in combined.get_requested_payments()[None]] == [[b"bob"], [b"carol"]]
        assert combined.is_valid()

        # Taking it pays every maker, and keeps the rest
        arbitrage_ph = Program.to([3, [], [], 1]).get_tree_hash()
        result = await sim_client.push_tx(
            cost_logger.add_cost("Concatenated offers", combined.to_valid_spend(arbitrage_ph))
        )
        assert result == (MempoolInclusionStatus.SUCCESS, None)
        await sim.farm_block()
        kept = await sim_client.get_coin_records_by_puzzle_hash(arbitrage_ph, include_spent_coins=False)
        assert sorted(cr.coin.amount for cr in kept) == [100]


def test_offer_requesting_an_asset_the_wallet_sdk_cannot_parse() -> None:
    """
    The wallet SDK has no driver for credential-restricted CATs, so their requested payments are parsed by the wallet,
    and the offer still round trips.
    """
    tail = str_to_tail_hash("restricted")
    driver = PuzzleInfo(
        {
            "type": AssetType.CAT.value,
            "tail": "0x" + tail.hex(),
            "also": {
                "type": AssetType.CR.value,
                "authorized_providers": ["0x" + bytes32.zeros.hex()],
                "proofs_checker": ProofsChecker(["kyc"]).program,
            },
        }
    )
    nonce = bytes32(b"\x01" * 32)
    requested_payments: dict[bytes32 | None, list[NotarizedPayment]] = {
        tail: [NotarizedPayment(acs_ph, uint64(5), nonce=nonce)],
        None: [NotarizedPayment(acs_ph, uint64(7), nonce=nonce)],
    }
    offer = Offer(requested_payments, WalletSpendBundle([], G2Element()), {tail: driver})

    parsed = Offer.from_bytes(bytes(offer))
    assert parsed.get_requested_amounts() == {tail: 5, None: 7}
    assert bytes(parsed) == bytes(offer)
    assert parsed.sdk_offer() is None
    assert parsed.arbitrage() == {tail: -5, None: -7}
