"""The never-off AllTanks machine (jm/beech-hack): the heat pump heats the
buffer, then the store, whatever the TOU schedule says, and turns off only
when the store is hot."""

import time
import uuid
from pathlib import Path

import pytest

from actors.local_control.house0.all_tanks_never_off import AllTanksNeverOffLocalControl
from actors.local_control_loader import LocalControl
from actors.hydronic.shared import dispatch_channels
from gwsproto.enums import LocalControlAllTanksState as S
from gwsproto.enums import SeasonalStorageMode, ServiceMode, TurnHpOnOff
from gwsproto.named_types import ActuatorsReady, FsmEvent, HeatingForecast
from gwsproto.names.core.node_names import CoreNodeNames
from gwsproto.names.hydronic_spaceheat.channel_names import HydronicSpaceheatChannelNames as HCN
from scada_app import ScadaApp
from tests.utils.scada_live_test_helper import ops_word_with

CONFIG = Path(__file__).parent.parent / "config"
LAYOUT = CONFIG / "gw.house0.willow.layout.json"
OPS = CONFIG / "gw.house0.willow.operational.params.json"


def f_x100(f: float) -> int:
    return round(f * 100)


def c_x100(f: float) -> int:
    return round((f - 32) * 5 / 9 * 100)


@pytest.fixture
def lc(tmp_path: Path) -> AllTanksNeverOffLocalControl:
    """The willow pair authored AllTanks heating, actuators initialized,
    sends captured from here on."""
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
    assert isinstance(facade._impl, AllTanksNeverOffLocalControl)
    inner = facade._impl
    inner.sent = []
    inner._send_to = lambda dst, payload, src=None: inner.sent.append((dst.name, payload))
    inner.process_actuators_ready(inner.layout.node(CoreNodeNames.primary_scada), ActuatorsReady())
    assert inner.actuators_initialized
    inner.sent.clear()
    return inner


def read_now(lc: AllTanksNeverOffLocalControl, channel: str, value: int) -> None:
    lc.data.record_latest(channel, value, int(time.time() * 1000))


def set_plant(
    lc: AllTanksNeverOffLocalControl,
    *,
    buffer_f: float,
    tank_top_f: float,
    return_f: float = 100.0,
) -> None:
    """A fresh forecast (RSWT 120 F) and fresh readings: every buffer layer
    at buffer_f, the store tank at tank_top_f on top and return_f below,
    the store cold pipe and hp-ewt at return_f."""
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
    tank = lc.layout.store_tanks[max(lc.layout.store_tanks)]
    read_now(lc, tank.depth1, f_x100(tank_top_f))
    read_now(lc, tank.depth2, f_x100(return_f))
    read_now(lc, tank.depth3, f_x100(return_f))
    read_now(lc, HCN.store_cold_pipe, c_x100(return_f))
    read_now(lc, HCN.hp_ewt, c_x100(return_f))
    assert lc.heating_forecast and lc.buffer_fresh()


def events(lc: AllTanksNeverOffLocalControl) -> list[str]:
    return [p.EventName for _, p in lc.sent if isinstance(p, FsmEvent)]


def test_loader_selects_never_off_for_all_tanks_heating(lc: AllTanksNeverOffLocalControl) -> None:
    assert lc.state == S.Initializing
    assert lc.STORE_HOT_F == 170 and lc.MAX_EWT_F == 155


def test_empty_buffer_turns_the_heat_pump_on(lc: AllTanksNeverOffLocalControl) -> None:
    set_plant(lc, buffer_f=100, tank_top_f=100)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreOff
    assert TurnHpOnOff.TurnOn in events(lc)
    assert TurnHpOnOff.TurnOff not in events(lc)


def test_full_buffer_charges_the_store_at_once_on_peak_and_in_defrost(
    lc: AllTanksNeverOffLocalControl, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_plant(lc, buffer_f=100, tank_top_f=100)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreOff
    monkeypatch.setattr(lc, "is_onpeak", lambda: True)
    monkeypatch.setattr(lc, "hp_in_defrost", lambda: True)
    lc.sent.clear()
    set_plant(lc, buffer_f=140, tank_top_f=100)
    lc.engage_brain()
    lc.engage_brain()  # Initializing -> HpOnStoreOff -> HpOnStoreCharge
    assert lc.state == S.HpOnStoreCharge
    assert "ChargeStore" in events(lc)
    assert TurnHpOnOff.TurnOff not in events(lc)


def test_store_hot_by_last_tank_top_turns_the_heat_pump_off(lc: AllTanksNeverOffLocalControl) -> None:
    set_plant(lc, buffer_f=140, tank_top_f=100)
    lc.engage_brain()
    lc.engage_brain()  # Initializing -> HpOnStoreOff -> HpOnStoreCharge
    assert lc.state == S.HpOnStoreCharge
    set_plant(lc, buffer_f=140, tank_top_f=169)
    lc.engage_brain()
    lc.engage_brain()  # Initializing -> HpOnStoreOff -> HpOnStoreCharge
    assert lc.state == S.HpOnStoreCharge
    lc.sent.clear()
    set_plant(lc, buffer_f=140, tank_top_f=170)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreOff
    assert TurnHpOnOff.TurnOff in events(lc)
    assert "DischargeStore" in events(lc)


def test_store_hot_by_return_water_turns_the_heat_pump_off(lc: AllTanksNeverOffLocalControl) -> None:
    set_plant(lc, buffer_f=140, tank_top_f=100)
    lc.engage_brain()
    lc.engage_brain()  # Initializing -> HpOnStoreOff -> HpOnStoreCharge
    assert lc.state == S.HpOnStoreCharge
    lc.sent.clear()
    set_plant(lc, buffer_f=140, tank_top_f=120, return_f=155)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreOff
    assert TurnHpOnOff.TurnOff in events(lc)


def test_buffer_emptying_while_charging_goes_back_to_the_buffer(lc: AllTanksNeverOffLocalControl) -> None:
    set_plant(lc, buffer_f=140, tank_top_f=100)
    lc.engage_brain()
    lc.engage_brain()  # Initializing -> HpOnStoreOff -> HpOnStoreCharge
    assert lc.state == S.HpOnStoreCharge
    lc.sent.clear()
    set_plant(lc, buffer_f=100, tank_top_f=120)
    lc.engage_brain()
    assert lc.state == S.HpOnStoreOff
    assert "DischargeStore" in events(lc)
    assert TurnHpOnOff.TurnOff not in events(lc)


def test_hot_store_discharges_then_the_heat_pump_restarts(lc: AllTanksNeverOffLocalControl) -> None:
    set_plant(lc, buffer_f=140, tank_top_f=170)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreOff
    # buffer empties, store still warmer than the buffer: discharge it
    lc.sent.clear()
    set_plant(lc, buffer_f=100, tank_top_f=160, return_f=130)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreDischarge
    assert "CloseRelay" in events(lc)
    assert TurnHpOnOff.TurnOn not in events(lc)
    # the store is spent: back to off, then the heat pump
    lc.sent.clear()
    set_plant(lc, buffer_f=100, tank_top_f=80, return_f=80)
    lc.engage_brain()
    assert lc.state == S.HpOffStoreOff
    lc.engage_brain()
    assert lc.state == S.HpOnStoreOff
    assert TurnHpOnOff.TurnOn in events(lc)


def test_on_peak_actuator_init_leaves_the_heat_pump_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The base machines turn the heat pump off when they initialize their
    actuators on-peak; this one never does."""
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
    inner = LocalControl(CoreNodeNames.local_control, app)._impl
    assert isinstance(inner, AllTanksNeverOffLocalControl)
    inner.sent = []
    inner._send_to = lambda dst, payload, src=None: inner.sent.append((dst.name, payload))
    monkeypatch.setattr(inner, "is_onpeak", lambda: True)
    inner.process_actuators_ready(inner.layout.node(CoreNodeNames.primary_scada), ActuatorsReady())
    assert inner.actuators_initialized
    assert TurnHpOnOff.TurnOff not in events(inner)
