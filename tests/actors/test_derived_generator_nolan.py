"""The derived generator on the Nolan sim pair: the zone setpoint log."""

import time
from pathlib import Path

import pytest

from actors.derived_generator import DerivedGenerator
from gwsproto.named_types import SingleReading
from gwsproto.names.core.node_names import CoreNodeNames
from scada_app import ScadaApp
from tests.actors.test_local_control_nolan import SPRUCE_LAYOUT, heating_ops


@pytest.fixture
def derived(tmp_path: Path) -> DerivedGenerator:
    settings = ScadaApp.get_settings()
    settings.paths.hardware_layout = SPRUCE_LAYOUT
    settings.paths.operational_params = heating_ops(tmp_path)
    settings.paths.mkdirs()
    scada_app = ScadaApp(app_settings=settings)
    scada_app.instantiate()
    return scada_app.get_communicator_as_type(CoreNodeNames.derived_generator, DerivedGenerator)


def test_setpoints_logged_once_per_period(
    derived: DerivedGenerator, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A setpoint reading logs one line with every zone once per
    SETPOINT_LOG_S; the next line waits for the boundary."""
    lines: list[str] = []
    monkeypatch.setattr(derived, "log", lines.append)
    monkeypatch.setattr(derived, "_send_to", lambda dst, msg: None)
    dc = derived.layout.derived_channels["zone1-bedrooms-set"]
    assert dc.Strategy == "simple-falling-edge-setpoint"
    now_ms = int(time.time() * 1000)

    def reading(name: str, value: int) -> SingleReading:
        return SingleReading(ChannelName=name, Value=value, ScadaReadTimeUnixMs=now_ms)

    # 20.0 C room, heat call on then off: the setpoint is learned at the fall.
    derived.handle_simple_falling_edge_setpoint(dc, reading("zone1-bedrooms-gw-temp", 2000))
    derived.handle_simple_falling_edge_setpoint(dc, reading("zone1-bedrooms-heat-call", 1))
    derived.handle_simple_falling_edge_setpoint(dc, reading("zone1-bedrooms-heat-call", 0))
    setpoint_lines = [ln for ln in lines if ln.startswith("Setpoints: ")]
    assert len(setpoint_lines) == 1
    first = setpoint_lines[0]
    assert "zone1-bedrooms-set n/a (room 68.0 F, call n/a, Unknown)" in first
    assert all(name in first for name in derived.simple_falling_edge_setpoint_states)

    derived.next_setpoint_log_ts = time.time() - 1
    derived.handle_simple_falling_edge_setpoint(dc, reading("zone1-bedrooms-gw-temp", 2000))
    setpoint_lines = [ln for ln in lines if ln.startswith("Setpoints: ")]
    assert len(setpoint_lines) == 2
    assert "zone1-bedrooms-set 68.0 F (room 68.0 F, call off, LastHeatCallEndTemp)" in setpoint_lines[1]
