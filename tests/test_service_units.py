"""The pi service units: settings the field depends on."""

from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
PI_UNITS = [REPO / "service" / "gwspaceheat.service", REPO / "service2" / "gwspaceheat2.service"]


def environment_of(unit: Path) -> dict[str, str]:
    """The NAME=value pairs of a unit's Environment= lines."""
    env: dict[str, str] = {}
    for line in unit.read_text().splitlines():
        if line.startswith("Environment="):
            name, _, value = line.removeprefix("Environment=").partition("=")
            env[name] = value
    return env


@pytest.mark.parametrize("unit", PI_UNITS, ids=lambda p: p.name)
def test_unit_enables_faulthandler(unit: Path) -> None:
    """A native abort (SIGABRT from glibc, or the systemd watchdog) writes every
    thread's Python traceback to the journal before the process dies."""
    assert environment_of(unit).get("PYTHONFAULTHANDLER") == "1"
