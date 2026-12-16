from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest

from chia.consensus.default_constants import update_testnet_overrides


@pytest.mark.parametrize(
    "configured_overrides",
    [
        {},
        {"MIN_PLOT_SIZE": 18},
        {"MAX_PLOT_SIZE": 32},
        {"HARD_FORK2_HEIGHT": 0xFFFFFFFA},
        {
            "FILTER_WINDOW_SIZE": 32,
            "HARD_FORK2_HEIGHT": 0xFFFFFFFA,
            "MAX_EFFECTIVE_PLOT_FILTER_BITS": 12,
            "MAX_PLOT_STRENGTH": 16,
            "NUMBER_ZERO_BITS_PLOT_FILTER_V2": 9,
            "PLOT_FILTER_V2_RELATIVE_HEIGHT": [
                90_000,
                80_000,
                70_000,
                60_000,
                50_000,
                40_000,
                30_000,
                20_000,
                10_000,
            ],
            "PLOT_V1_PHASE_OUT_EPOCH_BITS": 8,
        },
    ],
)
def test_testnet11(configured_overrides: dict[str, Any]) -> None:
    expected_overrides: dict[str, Any] = {
        "TESTNET": True,
        "PLOT_SIZE_V2": 28,
        "SOFT_FORK8_HEIGHT": 3755000,
        "SOFT_FORK9_HEIGHT": 3924000,
        "FILTER_WINDOW_SIZE": 16,
        "HARD_FORK2_HEIGHT": 5_086_000,
        "MAX_EFFECTIVE_PLOT_FILTER_BITS": 13,
        "MAX_PLOT_STRENGTH": 17,
        "NUMBER_ZERO_BITS_PLOT_FILTER_V2": 8,
        "PLOT_FILTER_V2_RELATIVE_HEIGHT": [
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
        "PLOT_V1_PHASE_OUT_EPOCH_BITS": 5,
    }
    expected_overrides.update(configured_overrides)

    overrides = deepcopy(configured_overrides)
    update_testnet_overrides("testnet11", overrides)
    assert overrides == expected_overrides


def test_testneta() -> None:
    overrides: dict[str, Any] = {}
    update_testnet_overrides("testneta", overrides)
    assert overrides == {
        "TESTNET": True,
        "MIN_PLOT_SIZE_V1": 18,
        "PLOT_SIZE_V2": 28,
        "SOFT_FORK8_HEIGHT": 3755000,
        "SOFT_FORK9_HEIGHT": 3924000,
        "HARD_FORK_HEIGHT": 3693395,
    }


def test_mainnet() -> None:
    overrides: dict[str, Any] = {}
    update_testnet_overrides("mainnet", overrides)
    assert overrides == {}
