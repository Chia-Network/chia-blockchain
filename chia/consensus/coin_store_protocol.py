from __future__ import annotations

from collections.abc import Collection
from contextlib import AbstractAsyncContextManager
from typing import Protocol

from chia_rs import CoinRecord, SpendBundleConditions
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint32, uint64

from chia.types.blockchain_format.coin import Coin

# A block's (generator_root, generator_refs_root). The same generator and refs
# always produce the same spends, so equal keys mean equal hints.
NewBlockHintKey = tuple[bytes32, bytes32]


class CoinStoreSnapshot(Protocol):
    """
    A consistent read view of the coin store, acquired via
    `CoinStoreProtocol.snapshot()`. All reads within one snapshot observe
    the same peak and coin set: a concurrent block advance or rollback does
    not change the answers mid-view.
    """

    def peak(self) -> tuple[uint32, bytes32] | None:
        """
        The (height, header_hash) pair the snapshot was taken at, or None
        if the database is empty
        """

    async def get_coin_records(self, coin_ids: Collection[bytes32]) -> list[CoinRecord]:
        """
        Returns the coin records for the specified coin ids, as of the
        snapshot. Missing ids are absent from the result
        """

    async def get_coins_added_at_height(self, height: uint32) -> list[CoinRecord]:
        """
        Returns the coins added at a specific height, as of the snapshot
        """

    async def get_coins_removed_at_height(self, height: uint32) -> list[CoinRecord]:
        """
        Returns the coins removed at a specific height, as of the snapshot
        """


class CoinStoreProtocol(Protocol):
    """
    The coin store interface used by `chia.consensus`.
    This is a substitute for importing from chia.full_node.coin_store directly.

    The concrete `CoinStore` has a much larger surface (puzzle hash queries,
    coin states, lineage lookups, etc.), but those methods serve RPCs and the
    wallet protocol, not consensus, so they are not part of this protocol.
    """

    async def is_empty(self) -> bool:
        """Check for coin records during node startup."""
        ...

    def snapshot(self) -> AbstractAsyncContextManager[CoinStoreSnapshot]:
        """
        Acquire a consistent read view of the current state. Reads made
        through the returned snapshot all observe the same peak and coin
        set, regardless of concurrent writes
        """
        ...

    def hint_new_block(self, conds: SpendBundleConditions, key: NewBlockHintKey) -> None:
        """
        Advisory: a block with these spends will probably be passed to
        `new_block()` soon, so the store may start preparing for it (e.g.
        reading ahead). Returns promptly, never raises, never awaits and never
        affects any result. Stores may ignore it, and may drop repeated keys.
        """
        ...

    async def new_block(
        self,
        height: uint32,
        timestamp: uint64,
        included_reward_coins: Collection[Coin],
        tx_additions: Collection[tuple[bytes32, Coin, bool]],
        tx_removals: list[bytes32],
    ) -> None:
        """
        Add a new block to the coin store
        """

    async def get_coin_records(self, coin_ids: Collection[bytes32]) -> list[CoinRecord]:
        """
        Returns the coin records for the specified coin ids
        """

    async def get_coins_added_at_height(self, height: uint32) -> list[CoinRecord]:
        """
        Returns the coins added at a specific height
        """

    async def get_coins_removed_at_height(self, height: uint32) -> list[CoinRecord]:
        """
        Returns the coins removed at a specific height
        """

    async def get_coin_commitments_root(self, height: uint32) -> bytes32:
        """
        Reconstructs the canonical block's coin commitments root at the given height from the coin store.
        """

    async def rollback_to_block(self, block_index: int) -> dict[bytes32, CoinRecord]:
        """
        Rolls back the blockchain to the specified block index
        """
