"""The manual-heat-pump AllTanks machine (jm/beech-hack): the call relay
can stop the unit and a person starts it; the machine tells the two apart
by the unit's draw, heats buffer then store while it runs, and runs the
house from the store while it is off."""

import time
import uuid
from pathlib import Path

import pytest

from actors.local_control.house0.all_tanks_manual_hp import (
    HP_SENSED_OFF,
    STORE_AND_BUFFER_COLD,
    AllTanksManualHpLocalControl,
)
from actors.local_control_loader import LocalControl
from actors.hydronic.shared import dispatch_channels
from gwsproto.enums import LocalControlAllTanksState as S
from gwsproto.enums import LocalControlTopState, SeasonalStorageMode, ServiceMode, TurnHpOnOff
from actors.in_process_messages import HouseCold, HouseWarm
from gwsproto.enums import LogLevel
from gwsproto.named_types import ActuatorsReady, FsmEvent, Glitch, HeatingForecast
from gwsproto.names.core.node_names import CoreNodeNames
from gwsproto.names.hydronic_spaceheat.channel_names import HydronicSpaceheatChannelNames as HCN
from gwproto.message import Message
from scada_app import ScadaApp
from tests.utils.scada_live_test_helper import ops_word_with

CONFIG = Path(__file__).parent.parent / "config"
LAYOUT = CONFIG / "gw.house0.willow.layout.json"
OPS = CONFIG / "gw.house0.willow.operational.params.json"

RUNNING_W = 7000
OFF_W = 80


def f_x100(f: float) -> int:
    return round(f * 100)


def c_x100(f: float) -> int:
    return round((f - 32) * 5 / 9 * 100)


def make(tmp_path: Path) -> AllTanksManualHpLocalControl:
    ops = ops_word_with(
        OPS, tmp_path / OPS.name,
        service_mode=ServiceMode.Heating,
        seasonal_storage_mode=SeasonalStorageMode.AllTanks,
    )
    settings = ScadaApp.get_settings()
    settings.paths.hardware_layout = LAYOUT
    settings.paths.operational_params = ops
    settings.paths.mkdirs()
    app = ScadaApp(app_settings=settings)
    app.instantiate()
    facade = LocalControl(CoreNodeNames.local_control, app)
    assert isinstance(facade._impl, AllTanksManualHpLocalControl)
    inner = facade._impl
    inner.sent = []
    inner._send_to = lambda dst, payload, src=None: inner.sent.append((dst.name, payload))
    return inner


@pytest.fixture
def lc(tmp_path: Path) -> AllTanksManualHpLocalControl:
    """The willow pair authored AllTanks heating, actuators initialized,
    sends captured from here on."""
    inner = make(tmp_path)
    inner.process_actuators_ready(inner.layout.node(CoreNodeNames.primary_scada), ActuatorsReady())
    assert inner.actuators_initialized
    inner.sent.clear()
    return inner


def read_now(lc: AllTanksManualHpLocalControl, channel: str, value: int) -> None:
    lc.data.record_latest(channel, value, int(time.time() * 1000))


def set_plant(
    lc: AllTanksManualHpLocalControl,
    *,
    buffer_f: float,
    tank_top_f: float,
    return_f: float = 100.0,
    hp_w: int = RUNNING_W,
) -> None:
    """A fresh forecast (RSWT 120 F) and fresh readings: every buffer layer
    at buffer_f, the store tank at tank_top_f on top and return_f below,
    the store cold pipe and hp-ewt at return_f, the heat pump drawing hp_w
    split over its two units."""
    now_s = time.time()
    top = int(now_s) // 3600 * 3600 + 3600
    lc.data.local_control_heating_forecast = HeatingForecast(
        FromGNodeAlias=lc.layout.scada_g_node_alias,
        Time=[top + 3600 * i for i in range(48)],
        AvgPowerKw=[3.0] * 48,
        RswtF=[120.0] * 48,
        RswtDeltaTF=[20.0] * 48,
        WeatherUid=str(uuid.uuid4()),
        ForecastCreatedS=int(now_s),
    )
    for ch in dispatch_channels(lc.layout):
        read_now(lc, ch, f_x100(buffer_f) if "depth" in ch else c_x100(buffer_f))
    for ch in (HCN.buffer.depth1, HCN.buffer.depth2, HCN.buffer.depth3):
        read_now(lc, ch, f_x100(buffer_f))
    for tank in lc.layout.store_tanks.values():
        read_now(lc, tank.depth1, f_x100(tank_top_f))
        read_now(lc, tank.depth2, f_x100(return_f))
        read_now(lc, tank.depth3, f_x100(return_f))
    read_now(lc, HCN.store_cold_pipe, c_x100(return_f))
    read_now(lc, HCN.hp_ewt, c_x100(return_f))
    set_draw(lc, hp_w)
    assert lc.heating_forecast and lc.buffer_fresh()


def set_draw(lc: AllTanksManualHpLocalControl, hp_w: int) -> None:
    read_now(lc, HCN.hp_odu_pwr, hp_w * 3 // 4)
    read_now(lc, HCN.hp_idu_pwr, hp_w - hp_w * 3 // 4)


def events(lc: AllTanksManualHpLocalControl) -> list[str]:
    return [p.EventName for _, p in lc.sent if isinstance(p, FsmEvent)]


def glitches(lc: AllTanksManualHpLocalControl) -> list[Glitch]:
    return [p for _, p in lc.sent if isinstance(p, Glitch)]


def running(lc: AllTanksManualHpLocalControl, **plant) -> None:
    """Initializing to HpOnStoreOff on an empty buffer with the unit running."""
    set_plant(lc, buffer_f=100, tank_top_f=100, **plant)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreOff
    lc.sent.clear()


def off_on_store(lc: AllTanksManualHpLocalControl) -> None:
    """HpOffStoreOff with the unit drawing nothing: Initializing to the
    HpOn half, then out by the sensed-off hold; the call opened long
    enough ago that a draw counts."""
    set_plant(lc, buffer_f=140, tank_top_f=140, hp_w=OFF_W)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreOff
    lc.engage_brain()
    lc.low_draw_since_s = time.time() - lc.OFF_HOLD_S - 1
    lc.engage_brain()
    assert lc.state == S.HpOffStoreOff
    assert TurnHpOnOff.TurnOff in events(lc)
    lc.call_opened_s = time.time() - lc.ON_SETTLE_S
    lc.sent.clear()


# --- selection and boot -----------------------------------------------------


def test_loader_selects_manual_hp_for_all_tanks_heating(lc: AllTanksManualHpLocalControl) -> None:
    assert lc.state == S.Initializing
    assert lc.STORE_HOT_F == 180 and lc.MAX_EWT_F == 165
    assert lc.OFF_BELOW_W == 500 and lc.ON_ABOVE_W == 2000
    assert lc.CHARGE_END_MARGIN_F == 5.0 and lc.PRE_PEAK_BUFFER_S == 3600
    assert lc.DEFROST_ODU_W == 2000


def test_on_peak_actuator_init_leaves_the_heat_pump_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The base machines turn the heat pump off when they initialize their
    actuators on-peak; this one never does: a unit running across a
    restart keeps running."""
    inner = make(tmp_path)
    monkeypatch.setattr(inner, "is_onpeak", lambda: True)
    inner.process_actuators_ready(inner.layout.node(CoreNodeNames.primary_scada), ActuatorsReady())
    assert inner.actuators_initialized
    assert TurnHpOnOff.TurnOff not in events(inner)


def test_a_running_unit_initializes_to_the_hp_on_half(lc: AllTanksManualHpLocalControl) -> None:
    set_plant(lc, buffer_f=100, tank_top_f=100)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreOff
    assert TurnHpOnOff.TurnOn in events(lc)
    assert TurnHpOnOff.TurnOff not in events(lc)


def test_a_unit_drawing_nothing_initializes_to_the_hp_on_half_and_leaves_by_the_hold(
    lc: AllTanksManualHpLocalControl,
) -> None:
    """A unit starting up, or in a short self cut-out, reads under the off
    line at boot; the call stays closed, and a dead unit moves to HpOff
    once the draw has been under the line for OFF_HOLD_S."""
    set_plant(lc, buffer_f=100, tank_top_f=100, hp_w=OFF_W)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreOff
    assert TurnHpOnOff.TurnOff not in events(lc)
    lc.engage_brain()  # starts the low-draw clock
    assert lc.state == S.HpOnStoreOff
    lc.low_draw_since_s = time.time() - lc.OFF_HOLD_S - 1
    lc.engage_brain()
    assert lc.state == S.HpOffStoreOff
    assert TurnHpOnOff.TurnOff in events(lc)


def test_no_draw_reading_initializes_as_running(lc: AllTanksManualHpLocalControl) -> None:
    set_plant(lc, buffer_f=140, tank_top_f=100)
    lc.data.flush_channel_from_latest(HCN.hp_odu_pwr)
    lc.data.flush_channel_from_latest(HCN.hp_idu_pwr)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreOff


# --- the HpOn half: buffer, then store, no warm-up wait, no defrost watch ---


def test_full_buffer_charges_the_store_at_once_and_in_defrost(
    lc: AllTanksManualHpLocalControl, monkeypatch: pytest.MonkeyPatch
) -> None:
    running(lc)
    monkeypatch.setattr(lc, "hp_in_defrost", lambda: True)
    set_plant(lc, buffer_f=140, tank_top_f=100)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreCharge
    assert "ChargeStore" in events(lc)
    assert TurnHpOnOff.TurnOff not in events(lc)


def test_store_hot_by_last_tank_top_ends_the_charge_then_opens_the_call_on_a_full_buffer(
    lc: AllTanksManualHpLocalControl,
) -> None:
    running(lc)
    set_plant(lc, buffer_f=140, tank_top_f=179)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreCharge
    lc.sent.clear()
    set_plant(lc, buffer_f=140, tank_top_f=180)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreOff
    assert "DischargeStore" in events(lc)
    assert TurnHpOnOff.TurnOff not in events(lc)
    lc.engage_brain()  # the buffer is full: off
    assert lc.state == S.HpOffStoreOff
    assert TurnHpOnOff.TurnOff in events(lc)


def test_a_hot_store_with_a_buffer_not_full_heats_the_buffer_first(lc: AllTanksManualHpLocalControl) -> None:
    """The charge ends on the hot store; the call stays closed until the
    buffer reads full."""
    running(lc)
    set_plant(lc, buffer_f=140, tank_top_f=100)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreCharge
    lc.sent.clear()
    set_plant(lc, buffer_f=110, tank_top_f=180)  # under the RSWT line: not full
    lc.engage_brain()
    assert lc.state == S.HpOnStoreOff
    lc.engage_brain()
    assert lc.state == S.HpOnStoreOff
    assert TurnHpOnOff.TurnOff not in events(lc)
    set_plant(lc, buffer_f=140, tank_top_f=180)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreOff
    assert TurnHpOnOff.TurnOff in events(lc)


def test_store_hot_by_return_water_ends_the_charge(lc: AllTanksManualHpLocalControl) -> None:
    running(lc)
    set_plant(lc, buffer_f=140, tank_top_f=100)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreCharge
    lc.sent.clear()
    set_plant(lc, buffer_f=140, tank_top_f=120, return_f=165)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreOff
    lc.engage_brain()
    assert lc.state == S.HpOffStoreOff
    assert TurnHpOnOff.TurnOff in events(lc)


def test_a_charge_ends_only_when_the_buffer_is_empty_by_the_margin(lc: AllTanksManualHpLocalControl) -> None:
    """The base's empty line is the near-term RSWT (120 F here); the
    charge runs CHARGE_END_MARGIN_F under it."""
    running(lc)
    set_plant(lc, buffer_f=140, tank_top_f=100)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreCharge
    line_f = lc.charge_end_buffer_f()
    assert line_f == 120 - lc.CHARGE_END_MARGIN_F
    set_plant(lc, buffer_f=line_f + 1, tank_top_f=120)
    assert lc.is_buffer_empty()
    lc.engage_brain()
    assert lc.state == S.HpOnStoreCharge
    lc.sent.clear()
    set_plant(lc, buffer_f=line_f - 1, tank_top_f=120)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreOff
    assert "DischargeStore" in events(lc)


def test_no_charge_starts_in_a_defrost(lc: AllTanksManualHpLocalControl) -> None:
    """Odu under DEFROST_ODU_W with the idu up is the LG's defrost; the
    charge waits for the odu to recover. A missing odu reading does not
    hold the charge."""
    running(lc)
    set_plant(lc, buffer_f=140, tank_top_f=100)
    read_now(lc, HCN.hp_odu_pwr, 1600)
    read_now(lc, HCN.hp_idu_pwr, 4400)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreOff
    assert events(lc) == []
    read_now(lc, HCN.hp_odu_pwr, 3300)  # throttled, not a defrost
    lc.engage_brain()
    assert lc.state == S.HpOnStoreCharge


def test_a_defrost_during_a_charge_does_not_end_it(lc: AllTanksManualHpLocalControl) -> None:
    running(lc)
    set_plant(lc, buffer_f=140, tank_top_f=100)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreCharge
    read_now(lc, HCN.hp_odu_pwr, 1600)
    read_now(lc, HCN.hp_idu_pwr, 4400)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreCharge


def test_no_charge_starts_in_the_hour_before_a_peak(
    lc: AllTanksManualHpLocalControl, monkeypatch: pytest.MonkeyPatch
) -> None:
    running(lc)
    monkeypatch.setattr(lc, "peak_opens_soon", lambda: True)
    set_plant(lc, buffer_f=140, tank_top_f=100)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreOff
    assert events(lc) == []


def test_a_charge_ends_in_the_hour_before_a_peak(
    lc: AllTanksManualHpLocalControl, monkeypatch: pytest.MonkeyPatch
) -> None:
    running(lc)
    set_plant(lc, buffer_f=140, tank_top_f=100)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreCharge
    lc.sent.clear()
    monkeypatch.setattr(lc, "peak_opens_soon", lambda: True)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreOff
    assert "DischargeStore" in events(lc)
    assert TurnHpOnOff.TurnOff not in events(lc)


def test_peak_opens_soon_reads_the_tariff(lc: AllTanksManualHpLocalControl, monkeypatch: pytest.MonkeyPatch) -> None:
    """Off-peak with a window opening inside PRE_PEAK_BUFFER_S is soon;
    inside the window, or with the window further off, is not."""
    calls: list[float] = []

    def window(at):
        calls.append(at.timestamp())
        return len(calls) == 2  # now: off-peak; an hour on: on-peak

    monkeypatch.setattr(lc, "in_onpeak_window", window)
    assert lc.peak_opens_soon()
    assert round(calls[1] - calls[0]) == lc.PRE_PEAK_BUFFER_S
    monkeypatch.setattr(lc, "in_onpeak_window", lambda at: True)
    assert not lc.peak_opens_soon()
    monkeypatch.setattr(lc, "in_onpeak_window", lambda at: False)
    assert not lc.peak_opens_soon()


def test_buffer_emptying_while_charging_goes_back_to_the_buffer(lc: AllTanksManualHpLocalControl) -> None:
    running(lc)
    set_plant(lc, buffer_f=140, tank_top_f=100)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreCharge
    lc.sent.clear()
    set_plant(lc, buffer_f=100, tank_top_f=120)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreOff
    assert "DischargeStore" in events(lc)
    assert TurnHpOnOff.TurnOff not in events(lc)


# --- the peak --------------------------------------------------------------


def test_a_peak_opening_turns_the_heat_pump_off(
    lc: AllTanksManualHpLocalControl, monkeypatch: pytest.MonkeyPatch
) -> None:
    running(lc)
    monkeypatch.setattr(lc, "is_onpeak", lambda: True)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreOff
    assert TurnHpOnOff.TurnOff in events(lc)


def test_a_peak_opening_while_charging_turns_the_heat_pump_off(
    lc: AllTanksManualHpLocalControl, monkeypatch: pytest.MonkeyPatch
) -> None:
    running(lc)
    set_plant(lc, buffer_f=140, tank_top_f=100)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreCharge
    lc.sent.clear()
    monkeypatch.setattr(lc, "is_onpeak", lambda: True)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreOff
    assert TurnHpOnOff.TurnOff in events(lc)
    assert "DischargeStore" in events(lc)


def test_a_unit_running_inside_a_peak_keeps_running(
    lc: AllTanksManualHpLocalControl, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the transition into a peak opens the call: a unit started by
    hand during the peak, or found running at boot inside one, stays on."""
    monkeypatch.setattr(lc, "is_onpeak", lambda: True)
    running(lc)
    set_plant(lc, buffer_f=140, tank_top_f=100)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreCharge
    lc.engage_brain()
    assert lc.state == S.HpOnStoreCharge
    assert TurnHpOnOff.TurnOff not in events(lc)


# --- the unit's draw: sensed off, sensed on ----------------------------------


def test_a_defrost_dip_does_not_read_as_off(lc: AllTanksManualHpLocalControl) -> None:
    """Under the line for less than OFF_HOLD_S, then back up: still on."""
    running(lc)
    set_draw(lc, 300)
    lc.low_draw_since_s = time.time() - lc.OFF_HOLD_S + 30
    lc.engage_brain()
    assert lc.state == S.HpOnStoreOff
    set_draw(lc, RUNNING_W)
    lc.engage_brain()
    assert lc.low_draw_since_s is None
    assert TurnHpOnOff.TurnOff not in events(lc)


def test_a_draw_held_under_the_line_opens_the_call_with_a_warning(lc: AllTanksManualHpLocalControl) -> None:
    running(lc)
    set_draw(lc, OFF_W)
    lc.engage_brain()  # first low read starts the clock
    assert lc.state == S.HpOnStoreOff
    lc.low_draw_since_s = time.time() - lc.OFF_HOLD_S - 1
    lc.engage_brain()
    assert lc.state == S.HpOffStoreOff
    assert TurnHpOnOff.TurnOff in events(lc)
    assert [g.Summary for g in glitches(lc)] == [HP_SENSED_OFF]
    assert glitches(lc)[0].Type == LogLevel.Warning


def test_a_draw_held_under_the_line_while_charging_opens_the_call(lc: AllTanksManualHpLocalControl) -> None:
    running(lc)
    set_plant(lc, buffer_f=140, tank_top_f=100)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreCharge
    set_draw(lc, OFF_W)
    lc.engage_brain()
    lc.low_draw_since_s = time.time() - lc.OFF_HOLD_S - 1
    lc.sent.clear()
    lc.engage_brain()
    assert lc.state == S.HpOffStoreOff
    assert TurnHpOnOff.TurnOff in events(lc)
    assert "DischargeStore" in events(lc)
    assert "OpenRelay" in events(lc)  # the store pump


def test_a_hand_start_closes_the_call_after_two_passes(lc: AllTanksManualHpLocalControl) -> None:
    off_on_store(lc)
    set_draw(lc, RUNNING_W)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreOff
    assert TurnHpOnOff.TurnOn not in events(lc)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreOff
    assert TurnHpOnOff.TurnOn in events(lc)


def test_a_single_high_read_does_not_count(lc: AllTanksManualHpLocalControl) -> None:
    off_on_store(lc)
    set_draw(lc, RUNNING_W)
    lc.engage_brain()
    set_draw(lc, OFF_W)
    lc.engage_brain()
    set_draw(lc, RUNNING_W)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreOff
    assert lc.high_draw_passes == 1


def test_the_draw_right_after_the_call_opens_is_not_a_hand_start(
    lc: AllTanksManualHpLocalControl, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The unit takes up to a minute to stop after the call opens; its
    draw in the ON_SETTLE_S after is not a start."""
    running(lc)
    monkeypatch.setattr(lc, "is_onpeak", lambda: True)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreOff
    lc.sent.clear()
    lc.engage_brain()
    lc.engage_brain()
    assert lc.state == S.HpOffStoreOff
    assert TurnHpOnOff.TurnOn not in events(lc)


def test_a_hand_start_during_a_discharge_stops_the_store_pump(lc: AllTanksManualHpLocalControl) -> None:
    off_on_store(lc)
    set_plant(lc, buffer_f=100, tank_top_f=140, hp_w=OFF_W)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreDischarge
    lc.sent.clear()
    set_draw(lc, RUNNING_W)
    lc.engage_brain()
    lc.engage_brain()
    assert lc.state == S.HpOnStoreOff
    assert TurnHpOnOff.TurnOn in events(lc)
    assert "OpenRelay" in events(lc)


# --- the HpOff half: the store, then the alert -------------------------------


def test_empty_buffer_with_a_useful_store_discharges(lc: AllTanksManualHpLocalControl) -> None:
    off_on_store(lc)
    set_plant(lc, buffer_f=100, tank_top_f=106, hp_w=OFF_W)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreDischarge
    assert "CloseRelay" in events(lc)
    assert TurnHpOnOff.TurnOn not in events(lc)


def test_a_store_inside_the_margin_is_not_useful(lc: AllTanksManualHpLocalControl) -> None:
    off_on_store(lc)
    set_plant(lc, buffer_f=100, tank_top_f=105, hp_w=OFF_W)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreOff


def test_discharge_ends_on_a_full_buffer(lc: AllTanksManualHpLocalControl) -> None:
    off_on_store(lc)
    set_plant(lc, buffer_f=100, tank_top_f=140, hp_w=OFF_W)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreDischarge
    lc.sent.clear()
    set_plant(lc, buffer_f=140, tank_top_f=140, hp_w=OFF_W)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreOff
    assert "OpenRelay" in events(lc)


def test_discharge_ends_on_a_spent_store(lc: AllTanksManualHpLocalControl) -> None:
    off_on_store(lc)
    set_plant(lc, buffer_f=100, tank_top_f=140, hp_w=OFF_W)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreDischarge
    lc.sent.clear()
    set_plant(lc, buffer_f=100, tank_top_f=100, hp_w=OFF_W)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreOff
    assert "OpenRelay" in events(lc)


def test_cold_buffer_and_store_raise_one_critical_glitch_and_no_boiler(lc: AllTanksManualHpLocalControl) -> None:
    off_on_store(lc)
    set_plant(lc, buffer_f=100, tank_top_f=100, hp_w=OFF_W)
    lc.engage_brain()
    lc.engage_brain()
    assert lc.state == S.HpOffStoreOff
    assert lc.top_state == LocalControlTopState.Normal
    assert [g.Summary for g in glitches(lc)] == [STORE_AND_BUFFER_COLD]
    assert glitches(lc)[0].Type == LogLevel.Critical
    assert "SwitchToBoiler" not in events(lc)


def test_the_cold_glitch_rearms_after_a_discharge(lc: AllTanksManualHpLocalControl) -> None:
    off_on_store(lc)
    set_plant(lc, buffer_f=100, tank_top_f=100, hp_w=OFF_W)
    lc.engage_brain()
    assert [g.Summary for g in glitches(lc)] == [STORE_AND_BUFFER_COLD]
    set_plant(lc, buffer_f=100, tank_top_f=140, hp_w=OFF_W)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreDischarge
    set_plant(lc, buffer_f=100, tank_top_f=100, hp_w=OFF_W)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreOff
    lc.engage_brain()
    assert [g.Summary for g in glitches(lc)] == [STORE_AND_BUFFER_COLD, STORE_AND_BUFFER_COLD]


def test_a_missing_store_reading_neither_discharges_nor_alerts(lc: AllTanksManualHpLocalControl) -> None:
    off_on_store(lc)
    set_plant(lc, buffer_f=100, tank_top_f=140, hp_w=OFF_W)
    for tank in lc.layout.store_tanks.values():
        for ch in (tank.depth1, tank.depth2, tank.depth3):
            lc.data.flush_channel_from_latest(ch)
    assert lc.store_top_f() is None
    lc.engage_brain()
    assert lc.state == S.HpOffStoreOff
    assert glitches(lc) == []


# --- the boiler: HouseCold only, left when the house is warm -----------------


def house_says(lc: AllTanksManualHpLocalControl, payload) -> None:
    lc.process_message(Message(Src=CoreNodeNames.cold_watch, Dst=lc.name, Payload=payload))


def test_house_cold_enters_backup_and_house_warm_leaves_it_on_peak(
    lc: AllTanksManualHpLocalControl, monkeypatch: pytest.MonkeyPatch
) -> None:
    off_on_store(lc)
    monkeypatch.setattr(lc, "is_onpeak", lambda: True)
    house_says(lc, HouseCold(Cause="test"))
    assert lc.top_state == LocalControlTopState.InBackup
    assert lc.state == S.Dormant
    assert "SwitchToBoiler" in events(lc)
    lc.sent.clear()
    house_says(lc, HouseWarm())
    assert lc.top_state == LocalControlTopState.Normal
    assert lc.leaves_cold_state()
