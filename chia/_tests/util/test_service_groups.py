from __future__ import annotations

import pytest

from chia.util.service_groups import services_for_groups, solver_starts_with_farmer


def test_services_for_groups() -> None:
    i = 0
    for service in services_for_groups(["harvester"]):
        assert service == "chia_harvester"
        i += 1
    assert i == 1

    for _ in services_for_groups(["daemon"]):
        # The loop should never be run
        assert False  # pragma: no cover


@pytest.mark.parametrize(
    "version, expected",
    [
        ("3.0.0", True),
        ("3.0.0b1.dev2", True),
        ("3.1.2", True),
        ("2.7.7", False),
        ("2.7.6.dev123", False),
        ("0.0.0", False),
        ("unknown", False),
    ],
)
def test_solver_starts_with_farmer(version: str, expected: bool) -> None:
    """
    Covers chia versions to make sure the solver starts with the farmer only on
    3.0 and later, not before and not when version is unknown.
    """
    assert solver_starts_with_farmer(version) == expected
