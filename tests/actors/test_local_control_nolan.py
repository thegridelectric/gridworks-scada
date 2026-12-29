"""Nolan local control: which machine the loader selects for a Nolan
layout, the layout axiom that rejects a plant-incomplete layout at decode,
and NolanBufferOnlyTou, the heating machine."""

import json
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import pytz
from gwproto.message import Message
from pydantic import ValidationError

from actors.hp_boss.sensing import HP_TRAITS, HpTraits, validated_hp_traits
from actors.local_control.nolan.buffer_only_tou import NolanBufferOnlyTou
from actors.local_control.nolan.living_rm import LivingRmState, LivingRmWatch
from actors.in_process_messages import HouseCold, HouseWarm
from actors.local_control_loader import LocalControl
from gwsproto.enums import (
    ChangeRelayState,
    ChangeValveState,
    ChangeZoneCallSource,
    DeviceType,
    LocalControlTopState,
    NolanLcBufferOnlyState,
    SeasonalStorageMode,
    ServiceMode,
    SimDeviceType,
    TurnHpOnOff,
    LogLevel,
)
from gwsproto.named_types import (
    FsmEvent,
    Glitch,
    OperationalParams,
    NolanLayout,
    SingleMachineState,
)
from gwsproto.names.core.node_names import CoreNodeNames
from gwsproto.names.hydronic_spaceheat.channel_names import (
    HydronicSpaceheatChannelNames as HCN,
)
from gwsproto.names.hydronic_spaceheat.node_names import (
    HydronicSpaceheatNodeNames as HSNN,
)
from gwsproto.names.nolan.node_names import NolanNodeNames
from scada_app import ScadaApp
from sema_to_dc import assemble_runtime_layout
from tests.utils.scada_live_test_helper import ops_word_with

LC_NAME = CoreNodeNames.local_control
SPRUCE_LAYOUT = Path(__file__).parent.parent / "config" / "gw.nolan.layout.json"
SPRUCE_OPS = (
    Path(__file__).parent.parent
    / "config"
    / "gw.nolan.operational.params.json"
)
ET = pytz.timezone("America/New_York")


def app_with(tmp_path: Path, service: ServiceMode, storage: SeasonalStorageMode) -> ScadaApp:
    path = ops_word_with(
        SPRUCE_OPS,
        tmp_path / SPRUCE_OPS.name,
        service_mode=service,
        seasonal_storage_mode=storage,
    )
    settings = ScadaApp.get_settings()
    settings.paths.hardware_layout = SPRUCE_LAYOUT
    settings.paths.operational_params = path
    settings.paths.mkdirs()
    return ScadaApp(app_settings=settings)


def test_nolan_all_tanks_selects_no_machine(tmp_path: Path) -> None:
    """A Nolan layout has a heating machine only for BufferOnly; AllTanks
    raises at selection."""
    scada_app = app_with(tmp_path, ServiceMode.Heating, SeasonalStorageMode.AllTanks)
    with pytest.raises(Exception, match="No local control machine"):
        scada_app.instantiate()


@pytest.mark.parametrize("storage", list(SeasonalStorageMode))
def test_nolan_cooling_is_not_implemented(tmp_path: Path, storage: SeasonalStorageMode) -> None:
    """A Nolan layout out of standby that authors Cooling stops at selection."""
    scada_app = app_with(tmp_path, ServiceMode.Cooling, storage)
    with pytest.raises(NotImplementedError, match="no cooling machine"):
        scada_app.instantiate()


def test_missing_plant_node_is_a_crash_not_a_degrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gw.nolan.layout axiom 5 forces the plant nodes to exist at decode;
    if construction ever sees one missing anyway, the actor crashes rather
    than run partially blind."""
    monkeypatch.setattr(NolanBufferOnlyTou, "REQUIRED_NODES", ("no-such-node",))
    scada_app = app_with(tmp_path, ServiceMode.Heating, SeasonalStorageMode.BufferOnly)
    with pytest.raises(ValueError, match="required node no-such-node"):
        scada_app.instantiate()


def dt(day: int, hour: int, minute: int) -> datetime:
    # 2026-08-10 is a Monday; day is the calendar day in that week
    return ET.localize(datetime(2026, 8, day, hour, minute))


def test_layout_without_plant_nodes_fails_decode() -> None:
    """The prevention itself: a Nolan layout missing a plant relay node is
    INVALID — axiom 5 (RequiredActuators) rejects it at decode, on the
    same static+ops assembly path the boot uses. The counterexample is
    built by typed mutation of a valid decode, re-validated at the
    boundary."""
    config = Path(__file__).parent.parent / "config"
    ops = OperationalParams.model_validate_json(
        (config / "gw.nolan.operational.params.json").read_text()
    )
    layout = NolanLayout.model_validate(
        assemble_runtime_layout(
            json.loads((config / "gw.nolan.layout.json").read_text()),
            ops.model_dump(by_alias=True, exclude_none=True),
        )
    )
    layout.ShNodes = [
        n for n in layout.ShNodes if n.Name != NolanNodeNames.iso_valve_relay
    ]
    with pytest.raises(ValueError, match="Axiom 5 \\(RequiredActuators\\)"):
        NolanLayout.model_validate(layout.model_dump(by_alias=True, exclude_none=True))


# ---- NolanBufferOnlyTou: the heating machine, on the Nolan sim pair ----


def heating_ops(tmp_path: Path, uses_backup_when_cold: bool | None = None) -> Path:
    """The spruce ops word authored for the heating machine: Heating,
    BufferOnly, the band at 130/90 as the fixture states it."""
    return ops_word_with(
        SPRUCE_OPS,
        tmp_path / SPRUCE_OPS.name,
        service_mode=ServiceMode.Heating,
        seasonal_storage_mode=SeasonalStorageMode.BufferOnly,
        uses_backup_when_cold=uses_backup_when_cold,
    )


def heating_machine(
    layout_path: Path,
    ops_path: Path,
    garage_setpoint_f: float | None = None,
    **setting_overrides: float | None,
) -> NolanBufferOnlyTou:
    settings = ScadaApp.get_settings()
    settings.paths.hardware_layout = layout_path
    settings.paths.operational_params = ops_path
    settings.garage_setpoint_f = garage_setpoint_f
    for name, value in setting_overrides.items():
        setattr(settings, name, value)
    settings.paths.mkdirs()
    scada_app = ScadaApp(app_settings=settings)
    scada_app.instantiate()
    lc = LocalControl(LC_NAME, scada_app)
    assert isinstance(lc._impl, NolanBufferOnlyTou)
    inner = lc._impl
    inner.sent = []
    inner._send_to = lambda dst, payload, src=None: inner.sent.append(
        (dst.name, payload)
    )
    return inner


@pytest.fixture
def heat(tmp_path: Path) -> NolanBufferOnlyTou:
    return heating_machine(SPRUCE_LAYOUT, heating_ops(tmp_path))


@pytest.fixture
def heat_with_backup(tmp_path: Path) -> NolanBufferOnlyTou:
    """Spruce using its buffer elements when cold."""
    return heating_machine(SPRUCE_LAYOUT, heating_ops(tmp_path, uses_backup_when_cold=True))


@pytest.fixture
def heat_garage68(tmp_path: Path) -> NolanBufferOnlyTou:
    """Spruce with the garage hack: the garage held at 68 F from its thermistor."""
    return heating_machine(SPRUCE_LAYOUT, heating_ops(tmp_path), garage_setpoint_f=68.0)


def commands(actor: NolanBufferOnlyTou) -> list[tuple[str, str]]:
    return [(dst, p.EventName) for dst, p in actor.sent if isinstance(p, FsmEvent)]


def hp_boss_events(actor: NolanBufferOnlyTou) -> list[FsmEvent]:
    return [
        p for dst, p in actor.sent
        if isinstance(p, FsmEvent) and dst == HSNN.hp_boss
    ]


def call_states(actor: NolanBufferOnlyTou) -> list[str]:
    return [
        p.State
        for _, p in actor.sent
        if isinstance(p, SingleMachineState)
        and p.StateEnum == NolanLcBufferOnlyState.enum_name()
    ]


def read_at(
    actor: NolanBufferOnlyTou, channel_name: str, value: int | None, age_s: float = 0
) -> None:
    """A reading of the channel taken age_s ago; None is no reading."""
    actor.data.record_latest(
        channel_name, value, None if value is None else int((time.time() - age_s) * 1000)
    )


def buffer_at(
    actor: NolanBufferOnlyTou, depth1_f: float, depth3_f: float, age_s: float = 0
) -> None:
    for name, f in ((HCN.buffer.depth1, depth1_f), (HCN.buffer.depth3, depth3_f)):
        raw = actor.layout.channel_registry.temperature_from_f(name, f).raw
        read_at(actor, name, raw, age_s)


OFFPEAK = dt(10, 13, 0)  # Monday 13:00, the midday shoulder
ONPEAK = dt(10, 17, 0)  # Monday 17:00, the evening peak

ZONE_RELEASE = [
    (f"zone{z}-{name}-failsafe-relay", ChangeZoneCallSource.SwitchToWallThermostat.value)
    if kind == "failsafe"
    else (f"zone{z}-{name}-ops-relay", ChangeRelayState.OpenRelay.value)
    for z, name in (
        (1, "bedrooms"),
        (2, "living-rm"),
        (3, "upstairs"),
        (4, "garage"),
        (5, "living-rm-fancoil"),
    )
    for kind in ("failsafe", "ops")
]
STORE_CLOSED = [
    (NolanNodeNames.charge_valve_relay, ChangeValveState.CloseValve.value),
    (HSNN.store_pump_relay, ChangeRelayState.OpenRelay.value),
]
ISO_OPEN = [(NolanNodeNames.iso_valve_relay, ChangeValveState.OpenValve.value)]
ELEMENTS_OFF = [
    (NolanNodeNames.buffer_top_elt_relay, ChangeRelayState.OpenRelay.value),
    (NolanNodeNames.buffer_bottom_elt_relay, ChangeRelayState.OpenRelay.value),
]
ELEMENTS_ON = [
    (NolanNodeNames.buffer_top_elt_relay, ChangeRelayState.CloseRelay.value),
    (NolanNodeNames.buffer_bottom_elt_relay, ChangeRelayState.CloseRelay.value),
]
CALL_ON = [(HSNN.hp_boss, TurnHpOnOff.TurnOn.value)]
CALL_OFF = [(HSNN.hp_boss, TurnHpOnOff.TurnOff.value)]


def test_heating_layout_selects_buffer_only_tou(heat: NolanBufferOnlyTou) -> None:
    assert heat.top_state == LocalControlTopState.Normal
    assert heat.call_state == NolanLcBufferOnlyState.Initializing


@pytest.mark.parametrize(
    "service, standby",
    [(ServiceMode.Heating, False), (ServiceMode.Cooling, False), (ServiceMode.Heating, True)],
)
def test_unknown_heat_pump_stops_the_scada_at_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, service: ServiceMode, standby: bool
) -> None:
    """A Nolan layout whose hp-odu device type has no traits row stops the
    scada at load in every local-control selection, naming the device type,
    the supported heat pumps and where the row goes."""
    monkeypatch.delitem(HP_TRAITS, SimDeviceType.SimHpOdu)
    ops_path = ops_word_with(
        SPRUCE_OPS,
        tmp_path / SPRUCE_OPS.name,
        standby=standby,
        service_mode=service,
        seasonal_storage_mode=SeasonalStorageMode.BufferOnly,
    )
    settings = ScadaApp.get_settings()
    settings.paths.hardware_layout = SPRUCE_LAYOUT
    settings.paths.operational_params = ops_path
    settings.paths.mkdirs()
    with pytest.raises(
        ValueError, match=r"SimHpOdu.*SamsungAE055FCYDCG.*actors/hp_boss/sensing\.py"
    ):
        ScadaApp(app_settings=settings).instantiate()


def test_hp_traits_keyed_by_device_type_members() -> None:
    assert all(isinstance(k, (DeviceType, SimDeviceType)) for k in HP_TRAITS)


def test_hp_traits_rows_go_through_their_formats() -> None:
    with pytest.raises(ValidationError):
        validated_hp_traits({DeviceType.SamsungAE055FCYDCG: HpTraits(500, -1, 120)})


def test_hp_traits_off_line_below_on_line() -> None:
    with pytest.raises(ValueError, match="off line 500 W is not below on line 80 W"):
        validated_hp_traits({DeviceType.SamsungAE055FCYDCG: HpTraits(80, 500, 120)})


def test_heating_boot_posture(heat: NolanBufferOnlyTou) -> None:
    """After ActuatorsReady: every zone on its thermostat with the scada
    relay open, the store circuit closed, the call open, the iso valve
    open; the secondary pump is never commanded here. The machine reports
    HpCallOff and nothing more."""
    heat.on_actuators_ready()
    assert commands(heat) == ZONE_RELEASE + STORE_CLOSED + ELEMENTS_OFF + CALL_OFF + ISO_OPEN
    assert call_states(heat) == [NolanLcBufferOnlyState.HpCallOff]
    assert all(e.FromHandle == heat.normal_node.handle for e in hp_boss_events(heat))


def test_heating_band_latch(heat: NolanBufferOnlyTou) -> None:
    """depth3 at the full threshold sets full; depth1 below the charge
    threshold clears it; between the two the latch holds."""
    heat.on_actuators_ready()
    buffer_at(heat, 100, 100)
    heat.update_band()
    assert not heat.buffer_full
    buffer_at(heat, 120, 130)
    heat.update_band()
    assert heat.buffer_full
    buffer_at(heat, 95, 110)
    heat.update_band()
    assert heat.buffer_full
    buffer_at(heat, 89, 110)
    heat.update_band()
    assert not heat.buffer_full
    buffer_at(heat, 100, 129)
    heat.update_band()
    assert not heat.buffer_full


def test_heating_band_logged_every_period(heat: NolanBufferOnlyTou) -> None:
    """The check logs the buffer against its band once per BAND_LOG_S."""
    lines: list[str] = []
    heat.log = lines.append  # type: ignore[method-assign]
    heat.on_actuators_ready()
    buffer_at(heat, 100, 110)
    heat.check(OFFPEAK)
    heat.check(OFFPEAK + timedelta(minutes=1))
    band = [ln for ln in lines if ln.startswith("band:")]
    assert len(band) == 1
    assert "depth1 100.0 F, depth3 110.0 F" in band[0]
    assert "charge below 90, full at 130" in band[0]
    assert "buffer_full=False" in band[0]
    assert "offpeak=True" in band[0]
    heat.check(OFFPEAK + timedelta(seconds=NolanBufferOnlyTou.BAND_LOG_S))
    assert len([ln for ln in lines if ln.startswith("band:")]) == 2


def test_heating_call_follows_tariff_and_band(heat: NolanBufferOnlyTou) -> None:
    heat.on_actuators_ready()
    buffer_at(heat, 80, 80)
    heat.sent.clear()
    heat.check(OFFPEAK)
    assert commands(heat) == CALL_ON
    assert call_states(heat) == [NolanLcBufferOnlyState.HpCallOn]
    heat.sent.clear()
    heat.check(OFFPEAK)
    assert commands(heat) == []
    heat.check(ONPEAK)
    assert commands(heat) == CALL_OFF
    assert call_states(heat) == [NolanLcBufferOnlyState.HpCallOff]
    heat.sent.clear()
    buffer_at(heat, 120, 130)  # full
    heat.check(OFFPEAK)
    assert commands(heat) == []
    buffer_at(heat, 85, 110)  # wants charge again
    heat.check(OFFPEAK)
    assert commands(heat) == CALL_ON
    heat.sent.clear()
    buffer_at(heat, 120, 130)  # full while the call is on
    heat.check(OFFPEAK)
    assert commands(heat) == CALL_OFF


def test_heating_call_opens_before_onpeak(heat: NolanBufferOnlyTou) -> None:
    """The call opens the heat pump's call-open lead before an on-peak
    window (two minutes for the sim row), and closes again at the window's
    own end."""
    assert heat.traits.call_open_lead_s == 120
    heat.on_actuators_ready()
    buffer_at(heat, 80, 80)
    heat.sent.clear()
    heat.check(dt(10, 15, 57))  # three minutes before the evening peak
    assert commands(heat) == CALL_ON
    heat.sent.clear()
    heat.check(dt(10, 15, 58))  # the lead: on-peak starts in two minutes
    assert commands(heat) == CALL_OFF
    heat.sent.clear()
    heat.check(dt(10, 16, 0))
    assert commands(heat) == []
    heat.check(dt(10, 19, 59))
    assert commands(heat) == []
    heat.check(dt(10, 20, 0))  # the end is not padded
    assert commands(heat) == CALL_ON


def test_heating_dormant_wake_reboots_the_posture(heat: NolanBufferOnlyTou) -> None:
    """A released tree is re-booted: the whole posture, the iso valve
    open, is commanded again on the wake."""
    heat.on_actuators_ready()
    for node in heat.my_actuators():  # admin has taken the tree
        node.Handle = f"admin.{node.Name}"
    heat.go_dormant()
    heat.sent.clear()
    for node in heat.layout.actuators:  # the scada hands the tree back first
        node.Handle = f"{heat.node.handle}.{node.Name}"
    heat.wake_up()
    assert commands(heat) == ZONE_RELEASE + STORE_CLOSED + ELEMENTS_OFF + CALL_OFF + ISO_OPEN


def test_heating_scada_blind(heat: NolanBufferOnlyTou) -> None:
    """Either buffer channel stale beyond five minutes blinds the band: the
    scada-blind node drives the call on the schedule alone; both fresh
    again re-boots Normal."""
    heat.on_actuators_ready()
    buffer_at(heat, 80, 80)
    heat.check(OFFPEAK)
    assert heat.call_state == NolanLcBufferOnlyState.HpCallOn
    heat.sent.clear()
    buffer_at(heat, 80, 80, age_s=301)
    heat.check(OFFPEAK)
    assert heat.top_state == LocalControlTopState.ScadaBlind
    assert call_states(heat) == [NolanLcBufferOnlyState.Dormant]
    assert commands(heat) == []  # off-peak: the call stays closed
    heat.check(ONPEAK)
    assert commands(heat) == CALL_OFF
    assert hp_boss_events(heat)[-1].FromHandle == heat.layout.local_control_scada_blind_node.handle
    heat.sent.clear()
    heat.check(OFFPEAK)
    assert commands(heat) == CALL_ON  # the schedule alone, blind to the band
    heat.sent.clear()
    buffer_at(heat, 120, 130)  # fresh again, and full
    heat.check(OFFPEAK)
    assert heat.top_state == LocalControlTopState.Normal
    assert call_states(heat) == [
        NolanLcBufferOnlyState.Initializing,
        NolanLcBufferOnlyState.HpCallOff,
    ]
    assert commands(heat) == ZONE_RELEASE + STORE_CLOSED + ELEMENTS_OFF + CALL_OFF + ISO_OPEN
    assert all(e.FromHandle == heat.normal_node.handle for e in hp_boss_events(heat))


def watch_says(actor: NolanBufferOnlyTou, payload: HouseCold | HouseWarm) -> None:
    actor.process_message(
        Message(Src=CoreNodeNames.cold_watch, Dst=LC_NAME, Payload=payload)
    )


def test_heating_cold_override(heat: NolanBufferOnlyTou) -> None:
    """The watch's cold message moves the tree under cold-override, where
    the call is closed whatever the tariff; its warm message holds
    through the peak and re-boots Normal off-peak."""
    heat.on_actuators_ready()
    buffer_at(heat, 80, 80)
    heat.check(ONPEAK)
    assert heat.call_state == NolanLcBufferOnlyState.HpCallOff
    heat.sent.clear()
    watch_says(heat, HouseCold(Cause="zone1-bedrooms cold"))
    assert heat.top_state == LocalControlTopState.ColdOverride
    assert call_states(heat) == [NolanLcBufferOnlyState.Dormant]
    assert commands(heat) == CALL_ON
    assert hp_boss_events(heat)[-1].FromHandle == heat.layout.local_control_cold_override_node.handle
    heat.sent.clear()
    heat.check(ONPEAK)
    heat.check(OFFPEAK)
    assert commands(heat) == []  # the call stays closed, blind to the tariff
    heat.sent.clear()
    buffer_at(heat, 80, 80, age_s=301)
    heat.check(ONPEAK)
    assert heat.top_state == LocalControlTopState.ColdOverride  # a blind band changes nothing here
    heat.offpeak = lambda now: False
    watch_says(heat, HouseWarm())
    assert heat.top_state == LocalControlTopState.ColdOverride  # warm on-peak holds
    assert commands(heat) == []
    del heat.offpeak
    buffer_at(heat, 120, 130)
    heat.check(OFFPEAK)
    assert heat.top_state == LocalControlTopState.Normal
    assert call_states(heat) == [
        NolanLcBufferOnlyState.Initializing,
        NolanLcBufferOnlyState.HpCallOff,
    ]
    assert commands(heat) == ZONE_RELEASE + STORE_CLOSED + ELEMENTS_OFF + CALL_OFF + ISO_OPEN
    assert all(e.FromHandle == heat.normal_node.handle for e in hp_boss_events(heat))


def element_commands(actor: NolanBufferOnlyTou) -> list[tuple[str, str]]:
    return [(dst, e) for dst, e in commands(actor) if dst.endswith("-elt-relay")]


def test_heating_not_using_backup_never_touches_the_elements(heat: NolanBufferOnlyTou) -> None:
    """UsesBackupWhenCold false: a cold house goes to ColdOverride and no
    element relay is ever closed; boot and the return to Normal open them."""
    heat.on_actuators_ready()
    assert element_commands(heat) == ELEMENTS_OFF
    buffer_at(heat, 80, 80)
    heat.check(ONPEAK)
    watch_says(heat, HouseCold(Cause="zone1-bedrooms cold"))
    assert heat.top_state == LocalControlTopState.ColdOverride
    heat.check(OFFPEAK)
    heat.check(ONPEAK)
    watch_says(heat, HouseWarm())
    heat.check(OFFPEAK)
    assert heat.top_state == LocalControlTopState.Normal
    assert element_commands(heat) == ELEMENTS_OFF + ELEMENTS_OFF
    assert not any(e == ChangeRelayState.CloseRelay.value for _, e in element_commands(heat))


def test_heating_in_backup(heat_with_backup: NolanBufferOnlyTou) -> None:
    """UsesBackupWhenCold true: the watch's cold message moves the tree
    under backup, opens the call and closes both buffer elements from it;
    the elements carry the house through the peak; the warm message
    off-peak re-boots Normal with the elements opened from n."""
    heat = heat_with_backup
    heat.on_actuators_ready()
    buffer_at(heat, 80, 80)
    heat.check(OFFPEAK)
    assert heat.call_state == NolanLcBufferOnlyState.HpCallOn
    heat.sent.clear()
    watch_says(heat, HouseCold(Cause="zone1-bedrooms cold"))
    assert heat.top_state == LocalControlTopState.InBackup
    assert call_states(heat) == [NolanLcBufferOnlyState.Dormant]
    assert commands(heat) == CALL_OFF + ELEMENTS_ON
    backup = heat.layout.local_control_backup_node
    assert hp_boss_events(heat)[-1].FromHandle == backup.handle
    assert heat.layout.hp_boss.handle == f"{backup.handle}.{heat.layout.hp_boss.name}"
    heat.sent.clear()
    heat.check(ONPEAK)
    heat.check(OFFPEAK)
    assert commands(heat) == []
    heat.offpeak = lambda now: False
    watch_says(heat, HouseWarm())
    assert heat.top_state == LocalControlTopState.InBackup  # warm on-peak holds
    del heat.offpeak
    heat.check(ONPEAK)
    assert heat.top_state == LocalControlTopState.InBackup
    buffer_at(heat, 120, 130)
    heat.check(OFFPEAK)
    assert heat.top_state == LocalControlTopState.Normal
    assert call_states(heat) == [
        NolanLcBufferOnlyState.Initializing,
        NolanLcBufferOnlyState.HpCallOff,
    ]
    assert commands(heat) == ZONE_RELEASE + STORE_CLOSED + ELEMENTS_OFF + CALL_OFF + ISO_OPEN
    assert all(e.FromHandle == heat.normal_node.handle for e in hp_boss_events(heat))


def test_heating_in_backup_from_call_off_sends_no_call(heat_with_backup: NolanBufferOnlyTou) -> None:
    heat = heat_with_backup
    heat.on_actuators_ready()
    buffer_at(heat, 80, 80)
    heat.check(ONPEAK)
    assert heat.call_state == NolanLcBufferOnlyState.HpCallOff
    heat.sent.clear()
    watch_says(heat, HouseCold(Cause="zone1-bedrooms cold"))
    assert commands(heat) == ELEMENTS_ON


def test_heating_admin_taking_the_tree_in_backup_leaves_the_elements_to_admin(
    heat_with_backup: NolanBufferOnlyTou,
) -> None:
    """GoDormant arrives once admin holds the tree, so the machine commands
    nothing; the wake re-boots and opens the elements from n."""
    heat = heat_with_backup
    heat.on_actuators_ready()
    watch_says(heat, HouseCold(Cause="zone1-bedrooms cold"))
    assert heat.top_state == LocalControlTopState.InBackup
    heat.sent.clear()
    for node in heat.my_actuators():  # admin has taken the tree
        node.Handle = f"admin.{node.Name}"
    heat.go_dormant()
    assert heat.top_state == LocalControlTopState.Dormant
    assert commands(heat) == []
    for node in heat.layout.actuators:  # the scada hands the tree back first
        node.Handle = f"{heat.node.handle}.{node.Name}"
    heat.wake_up()
    assert heat.top_state == LocalControlTopState.Normal
    assert element_commands(heat) == ELEMENTS_OFF


def test_heating_cold_with_a_blind_band_goes_to_cold_override(heat: NolanBufferOnlyTou) -> None:
    """The cold states need no band: HouseCold moves ScadaBlind to
    ColdOverride as it moves Normal, a repeat moves nothing, and the warm
    exit re-boots Normal, which goes blind again at its next check."""
    heat.on_actuators_ready()
    buffer_at(heat, 80, 80, age_s=301)
    heat.sent.clear()
    heat.check(ONPEAK)
    assert heat.top_state == LocalControlTopState.ScadaBlind
    assert call_states(heat) == [NolanLcBufferOnlyState.Dormant]
    heat.sent.clear()
    watch_says(heat, HouseCold(Cause="zone1-bedrooms cold"))
    assert heat.top_state == LocalControlTopState.ColdOverride
    assert call_states(heat) == []  # the call machine was already dormant
    assert commands(heat) == CALL_ON
    assert hp_boss_events(heat)[-1].FromHandle == heat.layout.local_control_cold_override_node.handle
    heat.sent.clear()
    watch_says(heat, HouseCold(Cause="zone1-bedrooms cold"))
    assert heat.top_state == LocalControlTopState.ColdOverride
    assert commands(heat) == []
    heat.offpeak = lambda now: False
    watch_says(heat, HouseWarm())
    assert heat.top_state == LocalControlTopState.ColdOverride  # warm on-peak holds
    del heat.offpeak
    heat.sent.clear()
    heat.check(OFFPEAK)
    assert heat.top_state == LocalControlTopState.Normal  # the warm exit re-boots Normal
    heat.check(OFFPEAK)
    assert heat.top_state == LocalControlTopState.ScadaBlind  # still blind, at the next check
    assert call_states(heat) == [
        NolanLcBufferOnlyState.Initializing,
        NolanLcBufferOnlyState.HpCallOff,
        NolanLcBufferOnlyState.HpCallOn,  # one Normal pass on the stale band, off-peak
        NolanLcBufferOnlyState.Dormant,
    ]


def test_heating_warm_offpeak_leaves_cold_override_at_once(heat: NolanBufferOnlyTou) -> None:
    heat.on_actuators_ready()
    buffer_at(heat, 80, 80)
    heat.check(OFFPEAK)
    heat.sent.clear()
    watch_says(heat, HouseCold(Cause="zone1-bedrooms cold"))
    assert heat.top_state == LocalControlTopState.ColdOverride
    heat.sent.clear()
    heat.offpeak = lambda now: True
    watch_says(heat, HouseWarm())
    assert heat.top_state == LocalControlTopState.Normal
    assert call_states(heat) == [
        NolanLcBufferOnlyState.Initializing,
        NolanLcBufferOnlyState.HpCallOff,
    ]


def test_heating_dormant_and_wake(heat: NolanBufferOnlyTou) -> None:
    """Admin takes the tree: Dormant, nothing commanded. Release re-boots:
    Initializing and the boot posture, never a resumed call."""
    heat.on_actuators_ready()
    buffer_at(heat, 80, 80)
    heat.check(OFFPEAK)
    assert heat.call_state == NolanLcBufferOnlyState.HpCallOn
    heat.sent.clear()
    for node in heat.my_actuators():  # admin has taken the tree
        node.Handle = f"admin.{node.Name}"
    heat.go_dormant()
    assert heat.top_state == LocalControlTopState.Dormant
    assert heat.call_state == NolanLcBufferOnlyState.Dormant
    assert commands(heat) == []
    heat.check(OFFPEAK)
    assert commands(heat) == []
    heat.sent.clear()
    for node in heat.layout.actuators:  # the scada hands the tree back first
        node.Handle = f"{heat.node.handle}.{node.Name}"
    heat.wake_up()
    assert heat.top_state == LocalControlTopState.Normal
    assert call_states(heat) == [
        NolanLcBufferOnlyState.Initializing,
        NolanLcBufferOnlyState.HpCallOff,
    ]
    assert commands(heat) == ZONE_RELEASE + STORE_CLOSED + ELEMENTS_OFF + CALL_OFF + ISO_OPEN


# ---- the garage hack ----

GARAGE_TEMP = "zone4-garage-gw-temp"
GARAGE_CALL_ON = [("zone4-garage-ops-relay", ChangeRelayState.CloseRelay.value)]
GARAGE_CALL_OFF = [("zone4-garage-ops-relay", ChangeRelayState.OpenRelay.value)]
GARAGE_ON_SCADA = [
    (
        f"zone{z}-{name}-failsafe-relay",
        ChangeZoneCallSource.SwitchToScada.value
        if name == "garage"
        else ChangeZoneCallSource.SwitchToWallThermostat.value,
    )
    if kind == "failsafe"
    else (f"zone{z}-{name}-ops-relay", ChangeRelayState.OpenRelay.value)
    for z, name in (
        (1, "bedrooms"),
        (2, "living-rm"),
        (3, "upstairs"),
        (4, "garage"),
        (5, "living-rm-fancoil"),
    )
    for kind in ("failsafe", "ops")
]


def garage_at(actor: NolanBufferOnlyTou, f: float, age_s: float = 0) -> None:
    raw = actor.layout.channel_registry.temperature_from_f(GARAGE_TEMP, f).raw
    read_at(actor, GARAGE_TEMP, raw, age_s)


def test_garage_hack_off_by_default(heat: NolanBufferOnlyTou) -> None:
    """Without the setting the machine has no garage circuit and the
    check never touches a zone relay."""
    assert heat.garage is None
    heat.on_actuators_ready()
    heat.sent.clear()
    garage_at(heat, 60)
    buffer_at(heat, 120, 130)
    heat.check(OFFPEAK)
    assert commands(heat) == []


def test_garage_hack_boot_posture(heat_garage68: NolanBufferOnlyTou) -> None:
    """With the setting, the boot puts the garage on the scada with its
    ops relay open; every other zone is on its thermostat as before."""
    heat = heat_garage68
    assert heat.garage is not None and heat.garage.Name == "garage"
    heat.on_actuators_ready()
    assert commands(heat) == GARAGE_ON_SCADA + STORE_CLOSED + ELEMENTS_OFF + CALL_OFF + ISO_OPEN
    assert not heat.garage_calling


def test_garage_hack_deadband(heat_garage68: NolanBufferOnlyTou) -> None:
    """Closed below 67.5 F, open above 68.5 F, held in between; a
    repeated decision sends nothing."""
    heat = heat_garage68
    heat.on_actuators_ready()
    buffer_at(heat, 120, 130)  # full: no HP call traffic in this test
    heat.sent.clear()
    garage_at(heat, 68.0)  # inside the band from open: holds open
    heat.check(OFFPEAK)
    assert commands(heat) == []
    garage_at(heat, 67.4)
    heat.check(OFFPEAK)
    assert commands(heat) == GARAGE_CALL_ON
    assert heat.garage_calling
    heat.sent.clear()
    heat.check(OFFPEAK)
    assert commands(heat) == []
    garage_at(heat, 68.4)  # inside the band from closed: holds closed
    heat.check(OFFPEAK)
    assert commands(heat) == []
    garage_at(heat, 68.6)
    heat.check(OFFPEAK)
    assert commands(heat) == GARAGE_CALL_OFF
    assert not heat.garage_calling
    heat.sent.clear()
    heat.check(ONPEAK)  # the garage call ignores the tariff
    garage_at(heat, 67.0)
    heat.check(ONPEAK)
    assert commands(heat) == GARAGE_CALL_ON


def test_garage_hack_holds_on_stale_reading(heat_garage68: NolanBufferOnlyTou) -> None:
    """A flatlined thermistor holds the last call and logs once per
    episode; a live reading again resumes the band."""
    heat = heat_garage68
    lines: list[str] = []
    heat.log = lines.append  # type: ignore[method-assign]
    heat.on_actuators_ready()
    buffer_at(heat, 120, 130)
    garage_at(heat, 67.0)
    heat.check(OFFPEAK)
    assert heat.garage_calling
    heat.sent.clear()
    garage_at(heat, 70.0, age_s=3600)
    heat.check(OFFPEAK)
    heat.check(OFFPEAK)
    assert commands(heat) == []
    assert heat.garage_calling
    stale = [ln for ln in lines if "no live reading" in ln]
    assert len(stale) == 1
    assert "call held closed" in stale[0]
    garage_at(heat, 70.0)
    heat.check(OFFPEAK)
    assert commands(heat) == GARAGE_CALL_OFF


def test_garage_hack_no_reading_yet_leaves_call_open(heat_garage68: NolanBufferOnlyTou) -> None:
    heat = heat_garage68
    heat.on_actuators_ready()
    buffer_at(heat, 120, 130)
    heat.sent.clear()
    heat.check(OFFPEAK)
    assert commands(heat) == []
    assert not heat.garage_calling


def test_garage_hack_reboot_reasserts_the_posture(heat_garage68: NolanBufferOnlyTou) -> None:
    """A dormant/wake cycle re-boots: the garage goes back on the scada
    with the call open, and the band drives it again from there."""
    heat = heat_garage68
    heat.on_actuators_ready()
    buffer_at(heat, 120, 130)
    garage_at(heat, 67.0)
    heat.check(OFFPEAK)
    assert heat.garage_calling
    for node in heat.my_actuators():  # admin has taken the tree
        node.Handle = f"admin.{node.Name}"
    heat.go_dormant()
    heat.sent.clear()
    heat.check(OFFPEAK)  # dormant: the garage band is silent too
    assert commands(heat) == []
    for node in heat.layout.actuators:  # the scada hands the tree back first
        node.Handle = f"{heat.node.handle}.{node.Name}"
    heat.wake_up()
    assert commands(heat) == GARAGE_ON_SCADA + STORE_CLOSED + ELEMENTS_OFF + CALL_OFF + ISO_OPEN
    assert not heat.garage_calling
    heat.sent.clear()
    heat.check(OFFPEAK)
    assert commands(heat) == GARAGE_CALL_ON


# ---- the living room watch ----

LR_ROOM = "zone2-living-rm-gw-temp"
LR_FLOOR = "zone2-living-rm-floor-temp"
LR_CALL = "zone2-living-rm-heat-call"
LR_SET = "zone2-living-rm-set"
FAN_TO_SCADA = [("zone5-living-rm-fancoil-failsafe-relay", ChangeZoneCallSource.SwitchToScada.value)]
FAN_TO_DIAL = [("zone5-living-rm-fancoil-failsafe-relay", ChangeZoneCallSource.SwitchToWallThermostat.value)]
FAN_ON = [("zone5-living-rm-fancoil-ops-relay", ChangeRelayState.CloseRelay.value)]
FAN_OFF = [("zone5-living-rm-fancoil-ops-relay", ChangeRelayState.OpenRelay.value)]
FLOOR_TO_SCADA = [("zone2-living-rm-failsafe-relay", ChangeZoneCallSource.SwitchToScada.value)]
FLOOR_TO_DIAL = [("zone2-living-rm-failsafe-relay", ChangeZoneCallSource.SwitchToWallThermostat.value)]
FLOOR_ON = [("zone2-living-rm-ops-relay", ChangeRelayState.CloseRelay.value)]
FLOOR_OFF = [("zone2-living-rm-ops-relay", ChangeRelayState.OpenRelay.value)]


@pytest.fixture
def heat_lr68(tmp_path: Path) -> NolanBufferOnlyTou:
    """Spruce with the living room watch: authorized 68 F, cap 70 F."""
    return heating_machine(
        SPRUCE_LAYOUT, heating_ops(tmp_path), living_rm_authorized_setpoint_f=68.0
    )


def room_at(actor: NolanBufferOnlyTou, f: float, age_s: float = 0) -> None:
    raw = actor.layout.channel_registry.temperature_from_f(LR_ROOM, f).raw
    read_at(actor, LR_ROOM, raw, age_s)


def floor_at(actor: NolanBufferOnlyTou, f: float) -> None:
    raw = actor.layout.channel_registry.temperature_from_f(LR_FLOOR, f).raw
    read_at(actor, LR_FLOOR, raw)


def dial(actor: NolanBufferOnlyTou, calling: bool, age_s: float = 0) -> None:
    read_at(actor, LR_CALL, 1 if calling else 0, age_s)


def learned_at(actor: NolanBufferOnlyTou, f: float) -> None:
    """The learned setpoint channel: the room at the dial's last call-off."""
    raw = actor.layout.channel_registry.temperature_from_f(LR_SET, f).raw
    read_at(actor, LR_SET, raw)


def glitches(actor: NolanBufferOnlyTou) -> list[Glitch]:
    return [p for _, p in actor.sent if isinstance(p, Glitch)]


def armed(heat: NolanBufferOnlyTou) -> LivingRmWatch:
    """Boot, settle the buffer full so the HP call is quiet, the dial's
    learned setpoint at the authorized 68 F, clear."""
    heat.on_actuators_ready()
    buffer_at(heat, 120, 130)
    floor_at(heat, 71.2)
    learned_at(heat, 68.0)
    heat.sent.clear()
    assert heat.living_rm is not None
    return heat.living_rm


def test_living_rm_off_by_default(heat: NolanBufferOnlyTou) -> None:
    assert heat.living_rm is None


def test_living_rm_construction(heat_lr68: NolanBufferOnlyTou) -> None:
    """The watch finds the floor and fan coil circuits, computes the
    thresholds from the settings, and the boot posture is unchanged."""
    w = heat_lr68.living_rm
    assert w is not None
    assert w.floor.Name == "living-rm" and w.fancoil.Name == "living-rm-fancoil"
    assert w.heat_call.Name == LR_CALL
    assert w.cap_f == 70.0
    assert w.raise_f == 0.3
    assert w.floor_hold.on_below_f == pytest.approx(69.80)
    assert w.floor_hold.off_above_f == pytest.approx(69.90)
    assert w.fancoil_hold.on_below_f == pytest.approx(69.60)
    assert w.fancoil_hold.off_above_f == pytest.approx(70.00)
    heat_lr68.on_actuators_ready()
    assert commands(heat_lr68) == ZONE_RELEASE + STORE_CLOSED + ELEMENTS_OFF + CALL_OFF + ISO_OPEN
    assert w.state == LivingRmState.DialHasZone


def test_living_rm_step_must_sit_below_cutin(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="floor step"):
        heating_machine(
            SPRUCE_LAYOUT, heating_ops(tmp_path),
            living_rm_authorized_setpoint_f=68.0, living_rm_floor_step_f=0.5,
        )


def test_living_rm_detects_a_raised_dial(heat_lr68: NolanBufferOnlyTou) -> None:
    """A floor call with the room at least raise_f above the learned
    setpoint is a raised dial: fan coil to the scada and on, one Warning
    glitch. A call at the learned setpoint, or a warm room with no call,
    is nothing."""
    heat = heat_lr68
    w = armed(heat)
    room_at(heat, 68.0)
    dial(heat, True)
    heat.check(OFFPEAK)
    room_at(heat, 68.4)
    dial(heat, False)
    heat.check(OFFPEAK)
    assert commands(heat) == [] and glitches(heat) == []
    dial(heat, True)
    heat.check(OFFPEAK)
    assert w.state == LivingRmState.FanAssist
    assert commands(heat) == FAN_TO_SCADA + FAN_ON
    g = glitches(heat)
    assert len(g) == 1 and g[0].Type == LogLevel.Warning and g[0].Summary == "living-rm-dial-raised"
    assert "68.4" in g[0].Details and "68.0" in g[0].Details


def test_living_rm_dial_resting_above_authorized_is_nothing(heat_lr68: NolanBufferOnlyTou) -> None:
    """The authorized setpoint is only the cap. A dial that rests above
    it, calling where its learned setpoint says it should, is not a raise:
    the spruce living room on 2026-12-28, dial at 68.9 F, authorized 68."""
    heat = heat_lr68
    w = armed(heat)
    learned_at(heat, 69.06)
    for room in (68.92, 68.94, 69.0):
        room_at(heat, room)
        dial(heat, True)
        heat.check(OFFPEAK)
        dial(heat, False)
        heat.check(OFFPEAK)
    assert w.state == LivingRmState.DialHasZone
    assert commands(heat) == [] and glitches(heat) == []


def test_living_rm_no_learned_setpoint_watches_nothing(heat_lr68: NolanBufferOnlyTou) -> None:
    """Until the dial's first call-off after boot there is no learned
    setpoint, and a call with a warm room is nothing."""
    heat = heat_lr68
    w = armed(heat)
    read_at(heat, LR_SET, None)
    room_at(heat, 69.5)
    dial(heat, True)
    heat.check(OFFPEAK)
    assert w.state == LivingRmState.DialHasZone
    assert commands(heat) == [] and glitches(heat) == []


def test_living_rm_dial_resting_at_the_cap_is_capped(heat_lr68: NolanBufferOnlyTou) -> None:
    """A floor call with the room at the cap is taken whatever the learned
    setpoint says: FanAssist with the fan coil held off, then Capped on
    the next check, with the Critical glitch."""
    heat = heat_lr68
    w = armed(heat)
    learned_at(heat, 70.4)
    room_at(heat, 70.3)
    dial(heat, True)
    heat.check(OFFPEAK)
    assert w.state == LivingRmState.FanAssist
    assert commands(heat) == FAN_TO_SCADA
    heat.check(OFFPEAK + timedelta(minutes=1))
    assert w.state == LivingRmState.Capped
    g = glitches(heat)
    assert [x.Summary for x in g] == ["living-rm-dial-raised", "living-rm-capped"]
    assert g[0].Type == LogLevel.Warning and g[1].Type == LogLevel.Critical


def test_living_rm_no_live_room_reading_watches_nothing(heat_lr68: NolanBufferOnlyTou) -> None:
    heat = heat_lr68
    armed(heat)
    dial(heat, True)
    heat.check(OFFPEAK)  # no room reading at all
    room_at(heat, 69.0, age_s=3600)  # flatlined
    heat.check(OFFPEAK)
    assert commands(heat) == []


def test_living_rm_fan_assist_follows_the_dial_and_releases(heat_lr68: NolanBufferOnlyTou) -> None:
    """In FanAssist the fan coil runs while the dial calls and the room is
    under the cap; fifteen minutes of a satisfied dial hands the fan coil
    back and the watch is DialHasZone with one glitch an hour at most."""
    heat = heat_lr68
    w = armed(heat)
    room_at(heat, 68.4)
    dial(heat, True)
    t = OFFPEAK
    heat.check(t)
    heat.sent.clear()
    dial(heat, False)
    heat.check(t + timedelta(minutes=1))
    assert commands(heat) == FAN_OFF
    heat.sent.clear()
    dial(heat, True)
    heat.check(t + timedelta(minutes=2))
    assert commands(heat) == FAN_ON
    heat.sent.clear()
    dial(heat, False)
    heat.check(t + timedelta(minutes=3))
    heat.check(t + timedelta(minutes=17))
    assert commands(heat) == FAN_OFF
    assert w.state == LivingRmState.FanAssist
    heat.check(t + timedelta(minutes=18, seconds=1))
    assert w.state == LivingRmState.DialHasZone
    assert commands(heat) == FAN_OFF + FAN_TO_DIAL
    heat.sent.clear()
    dial(heat, True)  # the dial goes up again twenty minutes after the first glitch
    heat.check(t + timedelta(minutes=20))
    assert w.state == LivingRmState.FanAssist
    assert commands(heat) == FAN_TO_SCADA + FAN_ON
    assert glitches(heat) == []


def test_living_rm_cap_and_two_stage_hold(heat_lr68: NolanBufferOnlyTou) -> None:
    """Room at the cap: the scada takes the floor and holds two-stage.
    The floor holds at cap - step; the fan coil cuts in only when the room
    sags past the cut-in, and both open above their bands."""
    heat = heat_lr68
    w = armed(heat)
    room_at(heat, 68.4)
    dial(heat, True)
    t = OFFPEAK
    heat.check(t)
    heat.sent.clear()
    room_at(heat, 70.1)
    heat.check(t + timedelta(minutes=1))
    assert w.state == LivingRmState.Capped
    assert commands(heat) == FLOOR_TO_SCADA + FLOOR_OFF + FAN_OFF
    g = glitches(heat)
    assert len(g) == 1 and g[0].Type == LogLevel.Critical and g[0].Summary == "living-rm-capped"
    assert "70.1" in g[0].Details
    heat.sent.clear()
    room_at(heat, 69.85)  # inside both bands: nothing
    heat.check(t + timedelta(minutes=2))
    assert commands(heat) == []
    room_at(heat, 69.7)  # below the floor's band, above the fan coil's cut-in
    heat.check(t + timedelta(minutes=3))
    assert commands(heat) == FLOOR_ON
    heat.sent.clear()
    room_at(heat, 69.5)  # sagging through the cut-in: stage two
    heat.check(t + timedelta(minutes=4))
    assert commands(heat) == FAN_ON
    heat.sent.clear()
    room_at(heat, 69.95)  # floor satisfied, fan coil holds to the cap
    heat.check(t + timedelta(minutes=5))
    assert commands(heat) == FLOOR_OFF
    heat.sent.clear()
    room_at(heat, 70.05)
    heat.check(t + timedelta(minutes=6))
    assert commands(heat) == FAN_OFF
    assert w.state == LivingRmState.Capped


def test_living_rm_probe_retakes_and_releases(heat_lr68: NolanBufferOnlyTou) -> None:
    """Every thirty minutes in Capped the floor goes back to its dial for
    one check. A calling dial means it is still above the cap: retake. An
    idle dial means it is satisfied: release everything to the dials."""
    heat = heat_lr68
    w = armed(heat)
    room_at(heat, 68.4)
    dial(heat, True)
    t = OFFPEAK
    heat.check(t)
    room_at(heat, 70.1)
    heat.check(t + timedelta(minutes=1))
    assert w.state == LivingRmState.Capped
    room_at(heat, 69.5)
    heat.check(t + timedelta(minutes=2))  # floor and fan coil on
    heat.sent.clear()
    t_probe = t + timedelta(minutes=31)
    heat.check(t_probe)
    assert w.state == LivingRmState.Probing
    assert commands(heat) == FAN_OFF + FLOOR_OFF + FLOOR_TO_DIAL
    heat.sent.clear()
    dial(heat, True)  # read after the probe started
    heat.check(t_probe + timedelta(minutes=1))
    assert w.state == LivingRmState.Capped
    assert commands(heat) == FLOOR_TO_SCADA + FLOOR_OFF
    heat.sent.clear()
    room_at(heat, 70.1)
    heat.check(t_probe + timedelta(minutes=32))
    assert w.state == LivingRmState.Probing
    heat.sent.clear()
    dial(heat, False)
    heat.check(t_probe + timedelta(minutes=33))
    assert w.state == LivingRmState.DialHasZone
    assert commands(heat) == FAN_TO_DIAL
    assert not w.fancoil_on and not w.floor_on


def test_living_rm_probe_without_a_fresh_reading_holds(heat_lr68: NolanBufferOnlyTou) -> None:
    heat = heat_lr68
    w = armed(heat)
    room_at(heat, 68.4)
    dial(heat, True)
    t = OFFPEAK
    heat.check(t)
    room_at(heat, 70.1)
    heat.check(t + timedelta(minutes=1))
    t_probe = t + timedelta(minutes=31)
    heat.check(t_probe)
    assert w.state == LivingRmState.Probing
    heat.sent.clear()
    dial(heat, True, age_s=3600)  # the only reading is stale
    heat.check(t_probe + timedelta(minutes=1))
    assert w.state == LivingRmState.Probing
    assert commands(heat) == []
    heat.check(t_probe + timedelta(minutes=3))
    assert w.state == LivingRmState.Capped
    assert commands(heat) == FLOOR_TO_SCADA + FLOOR_OFF


def test_living_rm_reboot_starts_over(heat_lr68: NolanBufferOnlyTou) -> None:
    """A dormant/wake cycle re-boots every zone onto its dial, and the
    watch starts from DialHasZone."""
    heat = heat_lr68
    w = armed(heat)
    room_at(heat, 68.4)
    dial(heat, True)
    heat.check(OFFPEAK)
    assert w.state == LivingRmState.FanAssist
    for node in heat.my_actuators():
        node.Handle = f"admin.{node.Name}"
    heat.go_dormant()
    for node in heat.layout.actuators:
        node.Handle = f"{heat.node.handle}.{node.Name}"
    heat.sent.clear()
    heat.wake_up()
    assert commands(heat) == ZONE_RELEASE + STORE_CLOSED + ELEMENTS_OFF + CALL_OFF + ISO_OPEN
    assert w.state == LivingRmState.DialHasZone and not w.fancoil_on
