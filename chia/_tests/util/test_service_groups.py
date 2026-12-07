from __future__ import annotations

from chia.util.service_groups import services_for_groups, validate_service


def test_services_for_groups() -> None:
    i = 0
    for service in services_for_groups(["harvester"]):
        assert service == "chia_harvester"
        i += 1
    assert i == 1

    for _ in services_for_groups(["daemon"]):
        # The loop should never be run
        assert False  # pragma: no cover


def test_solver_service_groups() -> None:
    # Farmers need a solver for V2 plots, so the daemon must be able to start one.
    assert list(services_for_groups(["solver"])) == ["chia_solver"]
    assert "chia_solver" in services_for_groups(["farmer"])
    assert "chia_solver" in services_for_groups(["all"])
    assert validate_service("chia_solver")
