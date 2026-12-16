from __future__ import annotations

from collections.abc import Generator, Iterable, KeysView

from packaging.version import Version

from chia import __version__


# The solver starts with the farmer from 3.0 on and 2.x releases cut from main
# don't have the solver autostart.
def solver_starts_with_farmer(version: str) -> bool:
    try:
        return Version(version).major >= 3
    except Exception:
        return False


SOLVER_STARTS_WITH_FARMER = solver_starts_with_farmer(__version__)
SOLVER_SERVICE = ["chia_solver"] if SOLVER_STARTS_WITH_FARMER else []

SERVICES_FOR_GROUP: dict[str, list[str]] = {
    "all": [
        "chia_harvester",
        "chia_timelord_launcher",
        "chia_timelord",
        *SOLVER_SERVICE,
        "chia_farmer",
        "chia_full_node",
        "chia_wallet",
        "chia_data_layer",
        "chia_data_layer_http",
    ],
    "daemon": [],
    # TODO: should this be `data_layer`?
    "data": ["chia_wallet", "chia_data_layer"],
    "data_layer_http": ["chia_data_layer_http"],
    "node": ["chia_full_node"],
    "harvester": ["chia_harvester"],
    "farmer": ["chia_harvester", *SOLVER_SERVICE, "chia_farmer", "chia_full_node", "chia_wallet"],
    "farmer-no-wallet": ["chia_harvester", *SOLVER_SERVICE, "chia_farmer", "chia_full_node"],
    "farmer-only": ["chia_farmer"],
    "timelord": ["chia_timelord_launcher", "chia_timelord", "chia_full_node"],
    "timelord-only": ["chia_timelord"],
    "timelord-launcher-only": ["chia_timelord_launcher"],
    "wallet": ["chia_wallet"],
    "introducer": ["chia_introducer"],
    "simulator": ["chia_full_node_simulator"],
    "crawler": ["chia_crawler"],
    "seeder": ["chia_crawler", "chia_seeder"],
    "seeder-only": ["chia_seeder"],
    "solver": ["chia_solver"],
}


def all_groups() -> KeysView[str]:
    return SERVICES_FOR_GROUP.keys()


def services_for_groups(groups: Iterable[str]) -> Generator[str, None, None]:
    for group in groups:
        yield from SERVICES_FOR_GROUP[group]


def validate_service(service: str) -> bool:
    return any(service in _ for _ in SERVICES_FOR_GROUP.values())
