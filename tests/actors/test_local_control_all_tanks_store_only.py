"""The store-only AllTanks machine (jm/beech-store-only): the heat pump is
not used; the store discharges into an empty buffer, stops at a full one,
and the house goes to the oil boiler when the buffer is empty and the
store is spent."""

import time
import uuid
from pathlib import Path

import pytest

from actors.in_process_messages import HouseCold, HouseWarm
from actors.local_control.house0.all_tanks_store_only import AllTanksStoreOnlyLocalControl
from actors.local_control.house0.all_tanks_tou import AllTanksTouLocalControl
from actors.local_control_loader import LocalControl
from actors.hydronic.shared import dispatch_channels
from gwsproto.enums import LocalControlAllTanksState as S
from gwsproto.enums import LocalControlTopState as T
from gwsproto.enums import (
    ChangeAquastatControl, ChangeHeatPumpControl, ChangeRelayState,
    SeasonalStorageMode, ServiceMode, TurnHpOnOff,
)
from gwproto.message import Message
from gwsproto.named_types import ActuatorsReady, FsmEvent, HeatingForecast
from gwsproto.names.core.node_names import CoreNodeNames
from gwsproto.names.hydronic_spaceheat.channel_names import HydronicSpaceheatChannelNames as HCN
from scada_app import ScadaApp
from tests.utils.scada_live_test_helper import ops_word_with

CONFIG = Path(__file__).parent.parent / "config"
LAYOUT = CONFIG / "gw.house0.willow.layout.json"
OPS = CONFIG / "gw.house0.willow.operational.params.json"
SOURCE = (
    Path(__file__).parent.parent.parent
    / "gw_spaceheat/actors/local_control/house0/all_tanks_store_only.py"
)


def f_x100(f: float) -> int:
    return round(f * 100)


def c_x100(f: float) -> int:
    return round((f - 32) * 5 / 9 * 100)


def build(tmp_path: Path) -> AllTanksStoreOnlyLocalControl:
    """The willow pair authored AllTanks heating; sends captured."""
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
    assert isinstance(facade._impl, AllTanksStoreOnlyLocalControl)
    inner = facade._impl
    inner.sent = []
    inner._send_to = lambda dst, payload, src=None: inner.sent.append((dst.name, payload))
    return inner


@pytest.fixture
def lc(tmp_path: Path) -> AllTanksStoreOnlyLocalControl:
    """Actuators initialized, sends captured from here on."""
    inner = build(tmp_path)
    inner.process_actuators_ready(inner.layout.node(CoreNodeNames.primary_scada), ActuatorsReady())
    assert inner.actuators_initialized
    inner.sent.clear()
    return inner


def read_now(lc: AllTanksStoreOnlyLocalControl, channel: str, value: int) -> None:
    lc.data.record_latest(channel, value, int(time.time() * 1000))


def set_plant(
    lc: AllTanksStoreOnlyLocalControl,
    *,
    buffer_f: float,
    store_top_f: float,
    store_rest_f: float = 100.0,
) -> None:
    """A fresh forecast (RSWT 120 F) and fresh readings: every buffer layer
    at buffer_f, the store's first tank at store_top_f on top and
    store_rest_f below."""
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
    tank = lc.layout.store_tanks[min(lc.layout.store_tanks)]
    assert tank.depth1 == lc.store_top_channel
    read_now(lc, tank.depth1, f_x100(store_top_f))
    read_now(lc, tank.depth2, f_x100(store_rest_f))
    read_now(lc, tank.depth3, f_x100(store_rest_f))
    read_now(lc, HCN.store_cold_pipe, c_x100(store_rest_f))
    read_now(lc, HCN.hp_ewt, c_x100(store_rest_f))
    assert lc.heating_forecast and lc.buffer_fresh()


def events(lc: AllTanksStoreOnlyLocalControl) -> list[str]:
    return [p.EventName for _, p in lc.sent if isinstance(p, FsmEvent)]


def relay_events(lc: AllTanksStoreOnlyLocalControl, relay_name: str) -> list[str]:
    return [p.EventName for dst, p in lc.sent if isinstance(p, FsmEvent) and dst == relay_name]


def watch_says(lc: AllTanksStoreOnlyLocalControl, payload: HouseCold | HouseWarm) -> None:
    lc.process_message(
        Message(Src=CoreNodeNames.cold_watch, Dst=lc.name, Payload=payload)
    )


def assert_boiler_posture(lc: AllTanksStoreOnlyLocalControl) -> None:
    layout = lc.layout
    assert lc.top_state == T.InBackup
    assert lc.state == S.Dormant
    assert ChangeAquastatControl.SwitchToBoiler in relay_events(lc, layout.aquastat_control_relay.name)
    assert ChangeHeatPumpControl.SwitchToTankAquastat in relay_events(lc, layout.hp_failsafe_relay.name)
    assert ChangeRelayState.OpenRelay in relay_events(lc, layout.store_pump_relay.name)
    assert TurnHpOnOff.TurnOn not in events(lc)


def test_loader_selects_store_only_for_all_tanks_heating(lc: AllTanksStoreOnlyLocalControl) -> None:
    assert lc.state == S.Initializing
    assert lc.STORE_MARGIN_F == 5.4


def test_source_has_no_turn_on_hp() -> None:
    """The machine never turns the heat pump on: no call site in its source."""
    assert "turn_on_hp" not in SOURCE.read_text()


def test_empty_buffer_with_a_useful_store_discharges(lc: AllTanksStoreOnlyLocalControl) -> None:
    set_plant(lc, buffer_f=100, store_top_f=150)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreDischarge
    assert ChangeRelayState.CloseRelay in relay_events(lc, lc.layout.store_pump_relay.name)
    assert "DischargeStore" in events(lc)
    assert TurnHpOnOff.TurnOn not in events(lc)


def test_full_buffer_stays_off(lc: AllTanksStoreOnlyLocalControl) -> None:
    set_plant(lc, buffer_f=140, store_top_f=150)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreOff
    assert ChangeRelayState.OpenRelay in relay_events(lc, lc.layout.store_pump_relay.name)
    assert TurnHpOnOff.TurnOn not in events(lc)


def test_discharge_stops_at_a_full_buffer_and_resumes_at_an_empty_one(
    lc: AllTanksStoreOnlyLocalControl,
) -> None:
    set_plant(lc, buffer_f=100, store_top_f=150)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreDischarge
    set_plant(lc, buffer_f=140, store_top_f=150)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreOff
    lc.sent.clear()
    set_plant(lc, buffer_f=100, store_top_f=150)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreDischarge
    assert ChangeRelayState.CloseRelay in relay_events(lc, lc.layout.store_pump_relay.name)
    assert TurnHpOnOff.TurnOn not in events(lc)


def test_spent_store_ends_the_discharge_then_the_boiler(lc: AllTanksStoreOnlyLocalControl) -> None:
    """Store top at the buffer top with the buffer part way: the discharge
    stops; on the next tick with the buffer empty the house goes to the
    boiler."""
    set_plant(lc, buffer_f=100, store_top_f=150)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreDischarge
    # the buffer part way (RSWT 120 F): top 125, bottom 100; the store down to the buffer top
    set_plant(lc, buffer_f=125, store_top_f=125)
    read_now(lc, HCN.buffer.depth3, f_x100(100))
    assert not lc.is_buffer_empty() and not lc.is_buffer_full()
    lc.engage_brain()
    assert lc.state == S.HpOffStoreOff
    assert ChangeRelayState.OpenRelay in relay_events(lc, lc.layout.store_pump_relay.name)
    set_plant(lc, buffer_f=100, store_top_f=100)
    lc.sent.clear()
    lc.engage_brain()
    assert_boiler_posture(lc)


def test_both_empty_at_init_goes_to_the_boiler(lc: AllTanksStoreOnlyLocalControl) -> None:
    set_plant(lc, buffer_f=100, store_top_f=103)
    lc.engage_brain()
    assert_boiler_posture(lc)


def test_both_empty_from_store_off_goes_to_the_boiler(lc: AllTanksStoreOnlyLocalControl) -> None:
    set_plant(lc, buffer_f=140, store_top_f=100)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreOff
    lc.sent.clear()
    set_plant(lc, buffer_f=100, store_top_f=103)
    lc.engage_brain()
    assert_boiler_posture(lc)


def test_both_empty_from_a_running_discharge_goes_to_the_boiler(
    lc: AllTanksStoreOnlyLocalControl,
) -> None:
    set_plant(lc, buffer_f=100, store_top_f=150)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreDischarge
    lc.sent.clear()
    set_plant(lc, buffer_f=100, store_top_f=98)
    lc.engage_brain()
    assert_boiler_posture(lc)


def test_in_backup_holds_until_the_store_is_recharged(lc: AllTanksStoreOnlyLocalControl) -> None:
    set_plant(lc, buffer_f=100, store_top_f=100)
    lc.engage_brain()
    assert lc.top_state == T.InBackup
    # the boiler fills the buffer; the store is still cold: hold
    set_plant(lc, buffer_f=140, store_top_f=100)
    assert not lc.leaves_cold_state()
    # a cold-watch episode while in backup leaves it in backup
    watch_says(lc, HouseCold(Cause="zone1 cold"))
    assert lc.top_state == T.InBackup
    watch_says(lc, HouseWarm())
    assert lc.top_state == T.InBackup
    assert not lc.house_cold
    # a missing store reading holds
    lc.data.latest_temperatures_f.pop(lc.store_top_channel, None)
    assert not lc.leaves_cold_state()
    # recharged by hand: 20 F over a full buffer
    set_plant(lc, buffer_f=140, store_top_f=160)
    assert lc.leaves_cold_state()
    lc.sent.clear()
    lc.trigger_zones_at_setpoint_offpeak()
    assert lc.top_state == T.Normal
    assert lc.state == S.HpOffStoreOff
    assert ChangeAquastatControl.SwitchToScada in relay_events(lc, lc.layout.aquastat_control_relay.name)
    assert TurnHpOnOff.TurnOff in events(lc)
    assert TurnHpOnOff.TurnOn not in events(lc)
    # and the next empty buffer discharges
    set_plant(lc, buffer_f=100, store_top_f=160)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreDischarge


def test_house_cold_in_normal_still_enters_backup(lc: AllTanksStoreOnlyLocalControl) -> None:
    set_plant(lc, buffer_f=100, store_top_f=150)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreDischarge
    lc.sent.clear()
    watch_says(lc, HouseCold(Cause="zone1 cold"))
    assert_boiler_posture(lc)
    assert lc.house_cold


@pytest.mark.parametrize("onpeak", [True, False])
def test_actuator_init_turns_the_heat_pump_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, onpeak: bool
) -> None:
    inner = build(tmp_path)
    monkeypatch.setattr(inner, "is_onpeak", lambda: onpeak)
    inner.process_actuators_ready(inner.layout.node(CoreNodeNames.primary_scada), ActuatorsReady())
    assert inner.actuators_initialized
    assert TurnHpOnOff.TurnOff in events(inner)
    assert TurnHpOnOff.TurnOn not in events(inner)


def test_base_cold_state_exit_is_unchanged() -> None:
    """The TOU base leaves a cold state when the house is not cold and it
    is off-peak; the method the store-only machine overrides."""
    assert AllTanksTouLocalControl.leaves_cold_state is not AllTanksStoreOnlyLocalControl.leaves_cold_state

    class Probe:
        house_cold = False
        def is_onpeak(self) -> bool:
            return False
    assert AllTanksTouLocalControl.leaves_cold_state(Probe())
    Probe.house_cold = True
    assert not AllTanksTouLocalControl.leaves_cold_state(Probe())
    Probe.house_cold = False
    Probe.is_onpeak = lambda self: True
    assert not AllTanksTouLocalControl.leaves_cold_state(Probe())
