from __future__ import annotations

import dataclasses

from chia_rs import CoinSpend, ConsensusConstants, SpendBundle, fast_forward_singleton, get_conditions_from_spendbundle
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint32, uint64

from chia.types.blockchain_format.coin import Coin
from chia.types.blockchain_format.serialized_program import SerializedProgram
from chia.types.internal_mempool_item import InternalMempoolItem
from chia.types.mempool_item import BundleCoinSpend, UnspentLineageInfo
from chia.util.errors import Err


@dataclasses.dataclass(frozen=True)
class DedupCoinSpend:
    solution: SerializedProgram
    cost: uint64
    atom_count: int = 0
    pair_count: int = 0


def set_next_singleton_version(
    current_singleton: Coin, singleton_additions: list[Coin], fast_forward_spends: dict[bytes32, UnspentLineageInfo]
) -> None:
    """
    Finds the next version of the singleton among its additions and updates the
    fast forward spends, currently chained together, accordingly

    Args:
        current_singleton: the current iteration of the singleton
        singleton_additions: the additions of the current singleton
        fast_forward_spends: in-out parameter of the spends currently chained together

    Raises:
        ValueError if none of the additions are considered to be the singleton's
        next iteration
    """
    singleton_child = next(
        (
            addition
            for addition in singleton_additions
            if addition.puzzle_hash == current_singleton.puzzle_hash and addition.amount == current_singleton.amount
        ),
        None,
    )
    if singleton_child is None:
        raise ValueError("Could not find fast forward child singleton.")
    # Keep track of this in order to chain the next ff
    fast_forward_spends[current_singleton.puzzle_hash] = UnspentLineageInfo(
        coin_id=singleton_child.name(),
        parent_id=singleton_child.parent_coin_info,
        parent_parent_id=current_singleton.parent_coin_info,
    )


def perform_the_fast_forward(
    unspent_lineage_info: UnspentLineageInfo,
    spend_data: BundleCoinSpend,
    fast_forward_spends: dict[bytes32, UnspentLineageInfo],
) -> tuple[CoinSpend, list[Coin]]:
    """
    Performs a singleton fast forward, including the updating of all previous
    additions to point to the most recent version, and updates the fast forward
    spends, currently chained together, accordingly

    Args:
        unspent_lineage_info: the singleton's most recent lineage information
        spend_data: the current spend's data
        fast_forward_spends: in-out parameter of the spends currently chained together

    Returns:
        CoinSpend: the new coin spend after performing the fast forward
        list[Coin]: the updated additions that point to the new coin to spend

    Raises:
        ValueError if none of the additions are considered to be the singleton's
        next iteration
    """
    singleton_ph = spend_data.coin_spend.coin.puzzle_hash
    singleton_amount = spend_data.coin_spend.coin.amount
    new_coin = Coin(unspent_lineage_info.parent_id, singleton_ph, singleton_amount)
    new_parent = Coin(unspent_lineage_info.parent_parent_id, singleton_ph, singleton_amount)
    # The fast forward rebases the spend onto the latest unspent version by
    # keeping the spent coin's puzzle hash and amount. That only produces a
    # valid spend if both the latest unspent coin and its parent actually have
    # that same amount (their coin IDs are derived from it). This is guarded at
    # admission by can_fast_forward_singleton, but the latest unspent version
    # can advance further between admission and block building onto a version
    # whose (parent's) amount differs, so we reject here too rather than
    # asserting on reachable input.
    if new_coin.name() != unspent_lineage_info.coin_id or new_parent.name() != unspent_lineage_info.parent_id:
        raise ValueError("Cannot fast forward singleton onto a version with a different amount")
    new_solution = SerializedProgram.from_bytes(
        fast_forward_singleton(spend=spend_data.coin_spend, new_coin=new_coin, new_parent=new_parent)
    )
    singleton_child = None
    patched_additions = []
    for addition in spend_data.additions:
        patched_addition = Coin(unspent_lineage_info.coin_id, addition.puzzle_hash, addition.amount)
        patched_additions.append(patched_addition)
        if addition.puzzle_hash == singleton_ph and addition.amount == singleton_amount:
            # We found the next version of this singleton
            singleton_child = patched_addition
    if singleton_child is None:
        raise ValueError("Could not find fast forward child singleton.")
    new_coin_spend = CoinSpend(new_coin, spend_data.coin_spend.puzzle_reveal, new_solution)
    # Keep track of this in order to chain the next ff
    fast_forward_spends[spend_data.coin_spend.coin.puzzle_hash] = UnspentLineageInfo(
        coin_id=singleton_child.name(),
        parent_id=singleton_child.parent_coin_info,
        parent_parent_id=unspent_lineage_info.parent_id,
    )
    return new_coin_spend, patched_additions


def can_fast_forward_singleton(*, unspent_lineage_info: UnspentLineageInfo, coin: Coin) -> bool:
    """
    A singleton fast forward rebases a spend onto the latest unspent version of
    the singleton, keeping the spent coin's puzzle hash and amount (see
    perform_the_fast_forward). That's only possible if both the latest unspent
    version and its parent actually have the same amount as the coin we're
    spending, since their coin IDs are derived from that amount. If the
    singleton's amount changed between the version we're spending and the latest
    unspent one (or its parent), the fast forward can't be performed.

    This is the regular (non-assert) check that must be done before admitting a
    fast forward spend, so that the reject in perform_the_fast_forward isn't
    reached for spends we could have rejected earlier.
    """
    rebased_coin = Coin(unspent_lineage_info.parent_id, coin.puzzle_hash, coin.amount)
    rebased_parent = Coin(unspent_lineage_info.parent_parent_id, coin.puzzle_hash, coin.amount)
    return (
        rebased_coin.name() == unspent_lineage_info.coin_id and rebased_parent.name() == unspent_lineage_info.parent_id
    )


@dataclasses.dataclass
class SkipDedup(BaseException):
    msg: str


@dataclasses.dataclass(frozen=True)
class IdenticalSpendDedup:
    deduplication_spends: dict[bytes32, DedupCoinSpend] = dataclasses.field(default_factory=dict)

    def get_deduplication_info(
        self, *, bundle_coin_spends: dict[bytes32, BundleCoinSpend]
    ) -> tuple[list[CoinSpend], uint64, int, int, list[Coin], dict[bytes32, DedupCoinSpend]]:
        """
        Checks all coin spends of a mempool item for deduplication eligibility and
        provides the caller with the necessary information that allows it to perform
        identical spend aggregation on that mempool item if possible.

        This does not mutate the deduplication state. The returned state update
        must be explicitly committed by the caller via
        `update_deduplication_spends()` once the item is confirmed to be included,
        so that items which are processed but ultimately dropped don't leave stale
        deduplication entries behind.

        Args:
            bundle_coin_spends: the mempool item's coin spends data

        Returns:
            list[CoinSpend]: list of unique coin spends in this mempool item
            uint64: the cost we're saving by deduplicating eligible coins
            int: the atoms we're saving by deduplicating eligible coins
            int: the pairs we're saving by deduplicating eligible coins
            list[Coin]: list of unique additions in this mempool item
            dict[bytes32, DedupCoinSpend]: the deduplication state update to
                commit via `update_deduplication_spends()` if the item ends up
                included

        Raises:
            ValueError to skip the mempool item we're currently in, if it's
            attempting to spend an dedup coin with a different solution than the
            one we're already deduplicating on.
        """
        cost_saving = 0
        atoms_saving = 0
        pairs_saving = 0
        unique_coin_spends: list[CoinSpend] = []
        unique_additions: list[Coin] = []
        # Map of coin ID to deduplication information
        new_dedup_spends: dict[bytes32, DedupCoinSpend] = {}
        # See if this item has coin spends that are eligible for deduplication
        for coin_id, spend_data in bundle_coin_spends.items():
            if not spend_data.eligible_for_dedup:
                unique_coin_spends.append(spend_data.coin_spend)
                unique_additions.extend(spend_data.additions)
                continue
            # See if we processed an item with this coin before
            dedup_coin_spend = self.deduplication_spends.get(coin_id)
            if dedup_coin_spend is None:
                # We didn't process an item with this coin before. If we end up including
                # this item, add this pair to deduplication_spends
                new_dedup_spends[coin_id] = DedupCoinSpend(
                    spend_data.coin_spend.solution,
                    spend_data.cost,
                    spend_data.atom_count,
                    spend_data.pair_count,
                )
                unique_coin_spends.append(spend_data.coin_spend)
                unique_additions.extend(spend_data.additions)
                continue
            # See if the solution was identical
            if dedup_coin_spend.solution != spend_data.coin_spend.solution:
                # This should not happen. DEDUP spends of the same coin with
                # different solutions are rejected in check_removals().
                raise SkipDedup("Solution is different from what we're deduplicating on")
            cost_saving += dedup_coin_spend.cost
            atoms_saving += spend_data.atom_count
            pairs_saving += spend_data.pair_count
        return (
            unique_coin_spends,
            uint64(cost_saving),
            atoms_saving,
            pairs_saving,
            unique_additions,
            new_dedup_spends,
        )

    def update_deduplication_spends(self, new_dedup_spends: dict[bytes32, DedupCoinSpend]) -> None:
        self.deduplication_spends.update(new_dedup_spends)

    def copy(self) -> IdenticalSpendDedup:
        return IdenticalSpendDedup(deduplication_spends=dict(self.deduplication_spends))


@dataclasses.dataclass(frozen=True)
class SingletonFastForward:
    fast_forward_spends: dict[bytes32, UnspentLineageInfo] = dataclasses.field(default_factory=dict)

    def process_fast_forward_spends(
        self, *, mempool_item: InternalMempoolItem, prev_tx_height: uint32, constants: ConsensusConstants
    ) -> tuple[dict[bytes32, BundleCoinSpend], dict[bytes32, UnspentLineageInfo]]:
        """
        Provides the caller with a map that has a proper state of fast
        forwarded coin spends and additions starting from the most recent
        unspent versions of the related singleton spends, along with fast
        forward state update that must be explicitly committed by the caller
        via `commit_fast_forward_state` after confirming the item will be
        included.

        Args:
            mempool_item: The internal mempool item to process
            constants: needed in order to refresh the mempool item if needed
            prev_tx_height: needed in order to refresh the mempool item if needed

        Returns:
            A tuple of: map of coin IDs to coin spends and metadata after fast
            forwarding, and the fast forward state update to commit if the item
            ends up included.

        Raises:
            ValueError if a fast forward cannot proceed (to prevent potential
            double spends), or if fast forwarding changed the item's cost (see
            below), so the item is skipped rather than included with a stale
            cost.
        """

        new_coin_spends = []
        new_bundle_coin_spends = {}
        fast_forwarded_spends = 0
        ff_state_update: dict[bytes32, UnspentLineageInfo] = {}
        for coin_id, spend_data in mempool_item.bundle_coin_spends.items():
            if not spend_data.supports_fast_forward:
                # Nothing to do for this spend, moving on
                new_coin_spends.append(spend_data.coin_spend)
                new_bundle_coin_spends[coin_id] = spend_data
                continue

            # NOTE: We need to support finding the most recent version of a singleton
            # both in the DB and in the current state of the block we are
            # building, in case we have already spent the singleton

            # See if we added a fast forward spend with this puzzle hash before
            unspent_lineage_info = self.fast_forward_spends.get(spend_data.coin_spend.coin.puzzle_hash)
            if unspent_lineage_info is None:
                # We didn't, so let's check the item's latest lineage info
                assert spend_data.latest_singleton_lineage is not None
                unspent_lineage_info = spend_data.latest_singleton_lineage
                # See if we're the most recent version
                if unspent_lineage_info.coin_id == coin_id:
                    # We are, so we don't need to fast forward, we just need to
                    # set the next version from our additions to chain ff spends
                    set_next_singleton_version(
                        current_singleton=spend_data.coin_spend.coin,
                        singleton_additions=spend_data.additions,
                        fast_forward_spends=ff_state_update,
                    )
                    # Nothing more to do for this spend, moving on
                    new_coin_spends.append(spend_data.coin_spend)
                    new_bundle_coin_spends[coin_id] = spend_data
                    continue
                # We're not the most recent version, so let's fast forward
                new_coin_spend, patched_additions = perform_the_fast_forward(
                    unspent_lineage_info=unspent_lineage_info,
                    spend_data=spend_data,
                    fast_forward_spends=ff_state_update,
                )
                new_bundle_coin_spends[new_coin_spend.coin.name()] = BundleCoinSpend(
                    coin_spend=new_coin_spend,
                    eligible_for_dedup=spend_data.eligible_for_dedup,
                    additions=patched_additions,
                    cost=spend_data.cost,
                    latest_singleton_lineage=ff_state_update.get(spend_data.coin_spend.coin.puzzle_hash),
                    atom_count=spend_data.atom_count,
                    pair_count=spend_data.pair_count,
                )
                # Update the list of coins spends that will make the new fast
                # forward spend bundle
                new_coin_spends.append(new_coin_spend)
                fast_forwarded_spends += 1
                # We're done here, moving on
                continue
            # We've added a ff spend with this puzzle hash before, so build on that
            # NOTE: As it's not possible to submit a transaction to the mempool that
            # spends the output of another transaction already in the mempool,
            # we don't need to check if we're the most recent version because
            # at this point we cannot be, so we must fast forward
            new_coin_spend, patched_additions = perform_the_fast_forward(
                unspent_lineage_info=unspent_lineage_info,
                spend_data=spend_data,
                fast_forward_spends=ff_state_update,
            )
            new_bundle_coin_spends[new_coin_spend.coin.name()] = BundleCoinSpend(
                coin_spend=new_coin_spend,
                eligible_for_dedup=spend_data.eligible_for_dedup,
                additions=patched_additions,
                cost=spend_data.cost,
                latest_singleton_lineage=ff_state_update.get(spend_data.coin_spend.coin.puzzle_hash),
                atom_count=spend_data.atom_count,
                pair_count=spend_data.pair_count,
            )
            # Update the list of coins spends that make the new fast forward bundle
            new_coin_spends.append(new_coin_spend)
            fast_forwarded_spends += 1
        if fast_forwarded_spends == 0:
            # Nothing was fast forwarded, so the cost is unchanged.
            return new_bundle_coin_spends, ff_state_update
        # Re-run the new spend bundle to make sure it remains valid, and to
        # check that its cost didn't change. Fast forwarding rewrites the
        # lineage proof's parent amount to the singleton's own amount, which can
        # have a different serialized length than the amount that was in the
        # original spend (this happens when the singleton's amount changed in an
        # earlier generation), and that changes the CLVM cost. We account for
        # this item using the cost we computed at admission, so rather than
        # tracking a changed cost through block building we simply reject the
        # fast forward when the cost changed. Such a spend won't be included; a
        # fresh spend against the current singleton can be submitted instead.
        new_sb = SpendBundle(coin_spends=new_coin_spends, aggregated_signature=mempool_item.aggregated_signature)
        try:
            new_conds = get_conditions_from_spendbundle(
                new_sb, uint64(constants.MAX_BLOCK_COST_CLVM), constants, prev_tx_height
            )
        # get_conditions_from_spendbundle raises a ValueError with an error code
        except ValueError as e:
            # Convert that to a ValidationError
            if len(e.args) > 1:
                error = Err(e.args[1])
                raise ValueError(f"Mempool item became invalid after singleton fast forward with error {error}.")
            else:
                raise ValueError(
                    "Mempool item became invalid after singleton fast forward with an unspecified error."
                )  # pragma: no cover
        # Interning can change the byte cost but the block builder measures
        # that itself so we compare only the execution and condition costs.
        new_cost = new_conds.execution_cost + new_conds.condition_cost
        admission_cost = mempool_item.conds.execution_cost + mempool_item.conds.condition_cost
        if new_cost != admission_cost:
            raise ValueError(
                "Singleton fast forward changed the spend's cost "
                f"({admission_cost} -> {new_cost}), rejecting the fast forward"
            )
        return new_bundle_coin_spends, ff_state_update

    def update_fast_forward_spends(self, ff_state_update: dict[bytes32, UnspentLineageInfo]) -> None:
        self.fast_forward_spends.update(ff_state_update)

    def copy(self) -> SingletonFastForward:
        return SingletonFastForward(fast_forward_spends=dict(self.fast_forward_spends))
