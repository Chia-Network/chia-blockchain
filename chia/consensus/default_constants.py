from __future__ import annotations

from typing import Any

from chia_rs import ConsensusConstants
from chia_rs.sized_bytes import bytes32
from chia_rs.sized_ints import uint8, uint16, uint32, uint64, uint128

from chia.util.hash import std_hash

AGG_SIG_DATA = bytes32.fromhex("ccd5bb71183532bff220ba46c268991a3ff07eb358e8255a65c30a2dce0e5fbb")

DEFAULT_CONSTANTS = ConsensusConstants(
    SLOT_BLOCKS_TARGET=uint32(32),
    MIN_BLOCKS_PER_CHALLENGE_BLOCK=uint8(16),  # Must be less than half of SLOT_BLOCKS_TARGET
    MAX_SUB_SLOT_BLOCKS=uint32(128),  # Must be less than half of SUB_EPOCH_BLOCKS
    NUM_SPS_SUB_SLOT=uint8(64),  # Must be a power of 2
    SUB_SLOT_ITERS_STARTING=uint64(2**27),
    # DIFFICULTY_STARTING is the starting difficulty for the first epoch, which is then further
    # multiplied by another factor of DIFFICULTY_CONSTANT_FACTOR, to be used in the VDF iter calculation formula.
    DIFFICULTY_CONSTANT_FACTOR=uint128(2**67),
    DIFFICULTY_STARTING=uint64(7),
    DIFFICULTY_CHANGE_MAX_FACTOR=uint32(3),  # The next difficulty is truncated to range [prev / FACTOR, prev * FACTOR]
    # These 3 constants must be changed at the same time
    SUB_EPOCH_BLOCKS=uint32(384),  # The number of blocks per sub-epoch, mainnet 384
    EPOCH_BLOCKS=uint32(4608),  # The number of blocks per epoch, mainnet 4608. Must be multiple of SUB_EPOCH_SB
    SIGNIFICANT_BITS=uint8(8),  # The number of bits to look at in difficulty and min iters. The rest are zeroed
    DISCRIMINANT_SIZE_BITS=uint16(1024),  # Max is 1024 (based on ClassGroupElement int size)
    NUMBER_ZERO_BITS_PLOT_FILTER_V1=uint8(
        9
    ),  # H(plot signature of the challenge) must start with these many zeroes, for v1 plots
    NUMBER_ZERO_BITS_PLOT_FILTER_V2=uint8(
        9
    ),  # V2 predictable filter starts at this many base bits before scheduled reductions
    MIN_PLOT_SIZE_V1=uint8(32),  # 32 for mainnet
    MAX_PLOT_SIZE_V1=uint8(50),
    PLOT_SIZE_V2=uint8(28),
    SUB_SLOT_TIME_TARGET=uint16(600),  # The target number of seconds per slot, mainnet 600
    NUM_SP_INTERVALS_EXTRA=uint8(3),  # The number of sp intervals to add to the signage point
    MAX_FUTURE_TIME2=uint32(2 * 60),  # The next block can have a timestamp of at most these many seconds in the future
    NUMBER_OF_TIMESTAMPS=uint8(11),  # Than the average of the last NUMBER_OF_TIMESTAMPS blocks
    # Used as the initial cc rc challenges, as well as first block back pointers, and first SES back pointer
    # We override this value based on the chain being run (testnet0, testnet1, mainnet, etc)
    # Default used for tests is std_hash(b'')
    GENESIS_CHALLENGE=bytes32.fromhex("e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"),
    # Forks of chia should change the AGG_SIG_*_ADDITIONAL_DATA values to provide
    # replay attack protection. This is set to mainnet genesis challenge
    AGG_SIG_ME_ADDITIONAL_DATA=AGG_SIG_DATA,
    AGG_SIG_PARENT_ADDITIONAL_DATA=std_hash(AGG_SIG_DATA + bytes([43])),
    AGG_SIG_PUZZLE_ADDITIONAL_DATA=std_hash(AGG_SIG_DATA + bytes([44])),
    AGG_SIG_AMOUNT_ADDITIONAL_DATA=std_hash(AGG_SIG_DATA + bytes([45])),
    AGG_SIG_PUZZLE_AMOUNT_ADDITIONAL_DATA=std_hash(AGG_SIG_DATA + bytes([46])),
    AGG_SIG_PARENT_AMOUNT_ADDITIONAL_DATA=std_hash(AGG_SIG_DATA + bytes([47])),
    AGG_SIG_PARENT_PUZZLE_ADDITIONAL_DATA=std_hash(AGG_SIG_DATA + bytes([48])),
    GENESIS_PRE_FARM_POOL_PUZZLE_HASH=bytes32.fromhex(
        "d23da14695a188ae5708dd152263c4db883eb27edeb936178d4d988b8f3ce5fc"
    ),
    GENESIS_PRE_FARM_FARMER_PUZZLE_HASH=bytes32.fromhex(
        "3d8765d3a597ec1d99663f6c9816d915b9f68613ac94009884c4addaefcce6af"
    ),
    MAX_VDF_WITNESS_SIZE=uint8(64),
    # Size of mempool = 10x the size of block
    MEMPOOL_BLOCK_BUFFER=uint8(10),
    # Max coin amount, fits into 64 bits
    MAX_COIN_AMOUNT=uint64((1 << 64) - 1),
    # Max block cost in clvm cost units
    MAX_BLOCK_COST_CLVM=uint64(11000000000),
    # The cost per byte of generator program
    COST_PER_BYTE=uint64(12000),
    WEIGHT_PROOF_THRESHOLD=uint8(2),
    BLOCKS_CACHE_SIZE=uint32(4608 + (128 * 4)),
    WEIGHT_PROOF_RECENT_BLOCKS=uint32(1000),
    # Allow up to 33 blocks per request. This defines the max allowed difference
    # between start and end in the block request message. But the range is
    # inclusive, so the max allowed range of 32 is a request for 33 blocks
    # (which is allowed)
    MAX_BLOCK_COUNT_PER_REQUESTS=uint32(32),
    MAX_GENERATOR_REF_LIST_SIZE=uint32(512),  # Number of references allowed in the block generator ref list
    POOL_SUB_SLOT_ITERS=uint64(37600000000),  # iters limit * NUM_SPS
    # June 2024
    HARD_FORK_HEIGHT=uint32(5496000),
    # TODO: todo_v2_plots finalize fork height
    HARD_FORK2_HEIGHT=uint32(0xFFFFFFFA),
    SOFT_FORK8_HEIGHT=uint32(8655000),
    SOFT_FORK9_HEIGHT=uint32(8655000),
    # starting at the hard fork 2 height, v1 plots will gradually be phased out,
    # and stop working entirely after (1 << this) many epochs
    PLOT_V1_PHASE_OUT_EPOCH_BITS=uint8(8),
    # June 2027
    PLOT_FILTER_128_HEIGHT=uint32(10542000),
    # June 2030
    PLOT_FILTER_64_HEIGHT=uint32(15592000),
    # June 2033
    PLOT_FILTER_32_HEIGHT=uint32(20643000),
    MIN_PLOT_STRENGTH=uint8(2),
    MAX_PLOT_STRENGTH=uint8(17),
    PLOT_FILTER_V2_RELATIVE_HEIGHT=[
        uint32(50_494_000),
        uint32(45_444_000),
        uint32(40_394_000),
        uint32(35_343_000),
        uint32(30_298_000),
        uint32(25_247_000),
        uint32(20_197_000),
        uint32(15_146_000),
        uint32(10_101_000),
    ],
    FILTER_WINDOW_SIZE=uint8(16),
    MAX_EFFECTIVE_PLOT_FILTER_BITS=uint8(13),
    TESTNET=False,
)


def update_testnet_overrides(network_id: str, overrides: dict[str, Any]) -> None:
    if network_id != "mainnet":
        overrides.setdefault("TESTNET", True)

    if network_id in {"testnet11", "testneta"}:
        if "PLOT_SIZE_V2" not in overrides:
            overrides["PLOT_SIZE_V2"] = 28
        if "SOFT_FORK8_HEIGHT" not in overrides:
            overrides["SOFT_FORK8_HEIGHT"] = 3755000
        if "SOFT_FORK9_HEIGHT" not in overrides:
            overrides["SOFT_FORK9_HEIGHT"] = 3924000
    if network_id == "testnet11":
        overrides.setdefault("FILTER_WINDOW_SIZE", 16)
        overrides.setdefault("HARD_FORK2_HEIGHT", 5_086_000)
        overrides.setdefault("MAX_EFFECTIVE_PLOT_FILTER_BITS", 13)
        overrides.setdefault("MAX_PLOT_STRENGTH", 17)
        overrides.setdefault("NUMBER_ZERO_BITS_PLOT_FILTER_V2", 8)
        overrides.setdefault(
            "PLOT_FILTER_V2_RELATIVE_HEIGHT",
            [
                5_000_000,
                4_000_000,
                3_000_000,
                2_000_000,
                1_000_000,
                18432,
                13824,
                9216,
                4608,
            ],
        )
        overrides.setdefault("PLOT_V1_PHASE_OUT_EPOCH_BITS", 5)
    if network_id == "testneta":
        if "HARD_FORK_HEIGHT" not in overrides:
            overrides["HARD_FORK_HEIGHT"] = 3693395
        if "MIN_PLOT_SIZE_V1" not in overrides:
            overrides["MIN_PLOT_SIZE_V1"] = 18
