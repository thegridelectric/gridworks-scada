"""The heat pump monitor's verdict on a called heat pump's power, and what a
House0 local control does with it: one critical glitch for an outage, the
heat pump left off (local control runs as on-peak, the store heating the
house) until it may be tried again, one critical glitch when no source of
heat works, and the outage kept across a restart."""

import json
import math
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from gwsproto.enums import DispatchRefusalReason, HpBossState, LocalControlTopState, LogLevel
from gwsproto.named_types import AllyGivesUp, Glitch, SingleMachineState
from gwsproto.names.core.node_names import CoreNodeNames
from gwsproto.names.house0.channel_names import House0ChannelNames as H0CN
from gwsproto.names.hydronic_spaceheat.channel_names import HydronicSpaceheatChannelNames as HCN
from gwsproto.names.hydronic_spaceheat.node_names import HydronicSpaceheatNodeNames as HSNN

from actors.hydronic.shared import HydronicNode
from actors.in_process_messages import HeatPumpDown, HouseWarm
from actors.local_control.house0.tou_base import (
    HEAT_PUMP_NOT_RUNNING,
    NO_WORKING_HEAT_SOURCE,
    LocalControlTouBase,
)
from actors.local_control_loader import LocalControl
from actors.procedural.heat_pump_monitor import HeatPumpMonitor
from actors.scada_data import HEAT_PUMP_DOWN_FILE
from tests.actors.test_cold_handling import WILLOW, heating_ops, make_app

MIN = 60.0
NOT_RUNNING = HeatPumpMonitor.HEAT_PUMP_NOT_RUNNING_MINUTES * MIN
RETRY = HeatPumpMonitor.HEAT_PUMP_RETRY_AFTER_HOURS * 3600.0
ON_W = HeatPumpMonitor.HEAT_PUMP_ON_THRESHOLD_W + 500
IDLE_W = 20

CHANNELS = (HCN.hp_odu_pwr, HCN.hp_idu_pwr, H0CN.hp_failsafe_relay_state)


class FakeData:
    def __init__(self) -> None:
        self.latest_machine_state: dict[str, SimpleNamespace] = {}
        self.values: dict[str, int] = {}

    def latest_value(self, channel_name: str, default: int | None = None) -> int | None:
        return self.values.get(channel_name, default)


def make_monitor(channels: tuple[str, ...] = CHANNELS) -> HeatPumpMonitor:
    data = FakeData()
    host = SimpleNamespace(
        layout=SimpleNamespace(data_channels=dict.fromkeys(channels)),
        data=data,
        channel_is_live=lambda name: name in data.values,
        log=lambda note: None,
    )
    return HeatPumpMonitor(host=host)


def call(m: HeatPumpMonitor, hp_boss: HpBossState = HpBossState.HpOn, failsafe: int = 1) -> None:
    m.host.data.latest_machine_state[HSNN.hp_boss] = SimpleNamespace(State=hp_boss)
    m.host.data.values[H0CN.hp_failsafe_relay_state] = failsafe


def power(m: HeatPumpMonitor, odu_w: int | None, idu_w: int | None = IDLE_W) -> None:
    for channel, watts in ((HCN.hp_odu_pwr, odu_w), (HCN.hp_idu_pwr, idu_w)):
        if watts is None:
            m.host.data.values.pop(channel, None)
        else:
            m.host.data.values[channel] = watts


@pytest.fixture
def monitor() -> HeatPumpMonitor:
    """A called heat pump drawing standby power."""
    m = make_monitor()
    call(m)
    power(m, IDLE_W)
    return m


def test_a_called_heat_pump_that_never_runs_fails_once_and_rests_until_the_retry(
    monitor: HeatPumpMonitor,
) -> None:
    assert not monitor.has_failed(0)
    assert not monitor.has_failed(NOT_RUNNING - 1)
    assert not monitor.down
    assert monitor.has_failed(NOT_RUNNING)
    assert monitor.down
    assert monitor.unavailable(NOT_RUNNING)
    assert monitor.unavailable(NOT_RUNNING + RETRY - 1)
    assert not monitor.unavailable(NOT_RUNNING + RETRY)
    # The clock starts over: the next failure needs a whole call
    assert not monitor.has_failed(NOT_RUNNING + 1)


def test_a_heat_pump_seen_running_starts_the_clock_over(monitor: HeatPumpMonitor) -> None:
    assert not monitor.has_failed(0)
    power(monitor, ON_W)
    assert not monitor.has_failed(NOT_RUNNING - 1)
    power(monitor, IDLE_W)
    assert not monitor.has_failed(NOT_RUNNING)
    assert not monitor.has_failed(2 * NOT_RUNNING - 1)
    assert monitor.has_failed(2 * NOT_RUNNING)


@pytest.mark.parametrize(
    ("hp_boss", "failsafe"),
    [
        (HpBossState.HpOff, 1),
        (HpBossState.PreparingToTurnOn, 1),
        (HpBossState.HpOn, 0),  # on its aquastat: InBackup or ScadaBlind
    ],
)
def test_a_heat_pump_not_called_never_fails(hp_boss: HpBossState, failsafe: int) -> None:
    m = make_monitor()
    call(m, hp_boss, failsafe)
    power(m, IDLE_W)
    assert not m.has_failed(0)
    assert not m.has_failed(10 * NOT_RUNNING)


def test_a_call_that_stops_starts_the_clock_over(monitor: HeatPumpMonitor) -> None:
    assert not monitor.has_failed(0)
    call(monitor, HpBossState.HpOff)
    assert not monitor.has_failed(NOT_RUNNING / 2)
    call(monitor)
    # The new call's clock starts on the pass that first sees it
    assert not monitor.has_failed(NOT_RUNNING)
    assert not monitor.has_failed(2 * NOT_RUNNING - 1)
    assert monitor.has_failed(2 * NOT_RUNNING)


def test_the_outdoor_and_indoor_draws_add_up(monitor: HeatPumpMonitor) -> None:
    half = HeatPumpMonitor.HEAT_PUMP_ON_THRESHOLD_W // 2 + 1
    power(monitor, half, half)
    assert monitor.is_running()
    power(monitor, half, None)
    assert not monitor.is_running()


def test_missing_outdoor_power_is_held_to_the_rule(monitor: HeatPumpMonitor) -> None:
    power(monitor, None, ON_W)
    assert not monitor.has_failed(0)
    assert monitor.has_failed(NOT_RUNNING)
    assert "readings are missing" in monitor.failure


def test_a_failed_retry_fails_again_and_a_run_ends_the_outage(monitor: HeatPumpMonitor) -> None:
    monitor.has_failed(0)
    assert monitor.has_failed(NOT_RUNNING)
    retry = NOT_RUNNING + RETRY
    assert not monitor.has_failed(retry)
    assert monitor.has_failed(retry + NOT_RUNNING)
    assert monitor.down
    assert monitor.unavailable(retry + NOT_RUNNING)

    power(monitor, ON_W)
    assert not monitor.has_failed(retry + NOT_RUNNING + 1)
    assert not monitor.down
    assert not monitor.unavailable(retry + NOT_RUNNING + 1)


def test_no_verdict_at_a_layout_without_heat_pump_power() -> None:
    m = make_monitor((H0CN.hp_failsafe_relay_state,))
    assert not m.enabled
    call(m)
    assert not m.has_failed(0)
    assert not m.has_failed(10 * NOT_RUNNING)


# ---- the House0 local control ----


@pytest.fixture
def impl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LocalControlTouBase:
    """Willow's local control off-peak, its sends captured, with the heat
    pump called and drawing standby power."""
    monkeypatch.setattr(HydronicNode, "is_onpeak", lambda self: False)
    return boot(tmp_path)


def boot(tmp_path: Path) -> LocalControlTouBase:
    app = make_app(WILLOW, heating_ops(tmp_path, WILLOW))
    lc = app.get_communicator_as_type(CoreNodeNames.local_control, LocalControl)
    assert lc is not None
    impl = lc._impl
    assert isinstance(impl, LocalControlTouBase)
    assert impl.heat_pump_monitor.enabled
    impl.sent = []
    impl._send_to = lambda dst, payload, src=None: impl.sent.append(payload)
    now_ms = int(time.time() * 1000)
    impl.data.latest_machine_state[HSNN.hp_boss] = SingleMachineState(
        MachineHandle=impl.layout.hp_boss.handle,
        StateEnum=HpBossState.enum_name(),
        State=HpBossState.HpOn,
        UnixMs=now_ms,
    )
    impl.data.record_latest(H0CN.hp_failsafe_relay_state, 1, now_ms)
    hp_power(impl, IDLE_W)
    return impl


def hp_power(impl: LocalControlTouBase, watts: int) -> None:
    now_ms = int(time.time() * 1000)
    impl.data.record_latest(HCN.hp_odu_pwr, watts, now_ms)
    impl.data.record_latest(HCN.hp_idu_pwr, IDLE_W, now_ms)


def glitches(impl: LocalControlTouBase, summary: str) -> list[Glitch]:
    return [p for p in impl.sent if isinstance(p, Glitch) and p.Summary == summary]


def downs(impl: LocalControlTouBase) -> list[HeatPumpDown]:
    return [p for p in impl.sent if isinstance(p, HeatPumpDown)]


def test_a_dead_heat_pump_is_left_off_until_the_retry_with_one_glitch(
    impl: LocalControlTouBase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(impl, "uses_backup_when_cold", lambda: True)
    assert not impl.is_onpeak()
    # Called since half a retry ago, by the monotonic clock unavailability is judged on.
    # In whole seconds, so that adding a wait and subtracting it again is exact.
    t = math.ceil(time.monotonic()) - RETRY / 2
    impl.check_heat_pump(t)
    impl.check_heat_pump(t + NOT_RUNNING - 1)
    assert glitches(impl, HEAT_PUMP_NOT_RUNNING) == []
    assert not impl.heat_pump_unavailable()

    impl.check_heat_pump(t + NOT_RUNNING)
    assert [g.Type for g in glitches(impl, HEAT_PUMP_NOT_RUNNING)] == [LogLevel.Critical]
    # The scada is told, and refuses dispatch while the heat pump is down
    assert len(downs(impl)) == 1
    assert impl.data.heat_pump_down
    # Local control runs as on-peak: the heat pump off, the store heating the house
    assert impl.heat_pump_unavailable()
    assert impl.is_onpeak()

    # A retry that fails again only logs
    retry = t + NOT_RUNNING + RETRY
    impl.check_heat_pump(retry)
    impl.check_heat_pump(retry + NOT_RUNNING)
    assert len(glitches(impl, HEAT_PUMP_NOT_RUNNING)) == 1
    assert len(downs(impl)) == 1

    # Seen running, the heat pump is available at once; a later outage glitches again
    hp_power(impl, ON_W)
    impl.check_heat_pump(retry + NOT_RUNNING + 1)
    assert not impl.heat_pump_unavailable()
    assert not impl.is_onpeak()
    assert not impl.data.heat_pump_down
    hp_power(impl, IDLE_W)
    later = retry + 2 * NOT_RUNNING
    impl.check_heat_pump(later)
    impl.check_heat_pump(later + NOT_RUNNING)
    assert len(glitches(impl, HEAT_PUMP_NOT_RUNNING)) == 2
    assert glitches(impl, NO_WORKING_HEAT_SOURCE) == []


def test_a_dead_heat_pump_without_a_backup_says_no_heat_source_works_once(
    impl: LocalControlTouBase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(impl, "uses_backup_when_cold", lambda: False)
    impl.check_heat_pump(0)
    assert glitches(impl, NO_WORKING_HEAT_SOURCE) == []
    impl.check_heat_pump(NOT_RUNNING)
    impl.check_heat_pump(NOT_RUNNING + 1)
    assert [g.Type for g in glitches(impl, NO_WORKING_HEAT_SOURCE)] == [LogLevel.Critical]

    # The backup comes back, then fails again: a second glitch
    monkeypatch.setattr(impl, "uses_backup_when_cold", lambda: True)
    impl.check_heat_pump(NOT_RUNNING + 2)
    monkeypatch.setattr(impl, "uses_backup_when_cold", lambda: False)
    impl.check_heat_pump(NOT_RUNNING + 3)
    assert len(glitches(impl, NO_WORKING_HEAT_SOURCE)) == 2


# ---- to backup and back ----


@pytest.fixture
def empty_house(impl: LocalControlTouBase, monkeypatch: pytest.MonkeyPatch) -> LocalControlTouBase:
    """A house in Normal whose heat pump just failed, its stores empty and
    its backup usable."""
    monkeypatch.setattr(impl, "uses_backup_when_cold", lambda: True)
    monkeypatch.setattr(impl, "stores_empty", lambda: True)
    monkeypatch.setattr(impl, "is_initializing", lambda: False)
    monkeypatch.setattr(impl, "in_onpeak_window", lambda at: False)
    impl.actuators_initialized = True
    impl.data.record_latest(HCN.usable_energy, 0, int(time.time() * 1000))
    fail_heat_pump(impl)
    return impl


def test_a_dead_heat_pump_with_empty_stores_needs_the_backup(
    empty_house: LocalControlTouBase,
) -> None:
    assert empty_house.top_state == LocalControlTopState.Normal
    assert not empty_house.house_cold
    assert empty_house.needs_backup_for_dead_heat_pump()
    empty_house.trigger_system_cold_event()
    assert empty_house.top_state == LocalControlTopState.InBackup
    assert not empty_house.needs_backup_for_dead_heat_pump()


@pytest.mark.parametrize(
    ("method", "value"),
    [
        ("stores_empty", False),
        ("uses_backup_when_cold", False),
        ("is_initializing", True),
        ("is_onpeak", False),  # the retry is under way
    ],
)
def test_no_backup_for_a_dead_heat_pump_while(
    empty_house: LocalControlTouBase, monkeypatch: pytest.MonkeyPatch, method: str, value: bool
) -> None:
    monkeypatch.setattr(empty_house, method, lambda: value)
    assert not empty_house.needs_backup_for_dead_heat_pump()


def test_no_backup_for_a_dead_heat_pump_before_the_usable_energy_is_known(
    empty_house: LocalControlTouBase,
) -> None:
    empty_house.data.record_latest(HCN.usable_energy, None, None)
    assert not empty_house.needs_backup_for_dead_heat_pump()


def test_no_backup_with_empty_stores_while_the_heat_pump_works(
    empty_house: LocalControlTouBase,
) -> None:
    hp_power(empty_house, ON_W)
    empty_house.check_heat_pump(time.monotonic())
    assert not empty_house.needs_backup_for_dead_heat_pump()


@pytest.mark.parametrize(("minutes_to_onpeak", "leaves"), [(10, False), (24, False), (26, True)])
def test_a_retry_leaves_backup_only_with_room_for_it_before_onpeak(
    empty_house: LocalControlTouBase,
    monkeypatch: pytest.MonkeyPatch,
    minutes_to_onpeak: int,
    leaves: bool,
) -> None:
    empty_house.trigger_system_cold_event()
    assert not empty_house.may_leave_cold_state()

    empty_house.heat_pump_monitor.failed_at_s = time.monotonic() - RETRY
    opens = datetime.now(empty_house.timezone) + timedelta(minutes=minutes_to_onpeak)
    monkeypatch.setattr(empty_house, "in_onpeak_window", lambda at: at >= opens)
    assert empty_house.may_leave_cold_state() is leaves

    watch = SimpleNamespace(Header=SimpleNamespace(Src=CoreNodeNames.cold_watch), Payload=HouseWarm())
    empty_house.process_message(watch)
    left = empty_house.top_state == LocalControlTopState.Normal
    assert left is leaves


def test_a_working_heat_pump_takes_the_house_back_right_before_onpeak(
    empty_house: LocalControlTouBase, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_house.trigger_system_cold_event()
    hp_power(empty_house, ON_W)
    empty_house.check_heat_pump(time.monotonic())
    opens = datetime.now(empty_house.timezone) + timedelta(minutes=10)
    monkeypatch.setattr(empty_house, "in_onpeak_window", lambda at: at >= opens)
    assert empty_house.may_leave_cold_state()


# ---- across a restart ----


def saved_file(impl: LocalControlTouBase) -> Path:
    return Path(impl.settings.paths.data_dir) / HEAT_PUMP_DOWN_FILE


def fail_heat_pump(impl: LocalControlTouBase) -> None:
    """The heat pump fails now, by the monotonic clock"""
    now_s = time.monotonic()
    impl.check_heat_pump(now_s - NOT_RUNNING)
    impl.check_heat_pump(now_s)
    assert impl.heat_pump_monitor.down


def test_a_restart_keeps_the_outage_until_the_heat_pump_runs(
    impl: LocalControlTouBase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(LocalControlTouBase, "uses_backup_when_cold", lambda self: True)
    assert not saved_file(impl).exists()
    fail_heat_pump(impl)

    restarted = boot(tmp_path)
    assert restarted.data.heat_pump_down
    assert restarted.heat_pump_unavailable()
    assert restarted.is_onpeak()
    # The retry is due when it was, and one that fails does not glitch again.
    # In whole seconds, so that adding a wait and subtracting it again is exact.
    retry = math.ceil(time.monotonic()) + RETRY
    assert not restarted.heat_pump_monitor.unavailable(retry)
    restarted.check_heat_pump(retry)
    restarted.check_heat_pump(retry + NOT_RUNNING)
    assert restarted.heat_pump_monitor.unavailable(retry + NOT_RUNNING)
    assert glitches(restarted, HEAT_PUMP_NOT_RUNNING) == []
    assert downs(restarted) == []

    hp_power(restarted, ON_W)
    restarted.check_heat_pump(retry + NOT_RUNNING + 1)
    assert not saved_file(restarted).exists()
    assert not boot(tmp_path).data.heat_pump_down


@pytest.mark.parametrize(
    ("age_s", "unavailable"),
    [
        (RETRY - 5 * MIN, True),
        (RETRY + 5 * MIN, False),  # the retry came due while the scada was off
        (-RETRY, True),  # the clock was set back: as if it failed just now
    ],
)
def test_the_wait_for_the_retry_goes_on_through_a_restart(
    impl: LocalControlTouBase, tmp_path: Path, age_s: float, unavailable: bool
) -> None:
    saved_file(impl).write_text(
        json.dumps({"FailedUnixS": int(time.time() - age_s), "Failure": "never ran"})
    )
    restarted = boot(tmp_path)
    assert restarted.data.heat_pump_down
    assert restarted.heat_pump_unavailable() is unavailable


@pytest.mark.parametrize("text", ["", "{}", "[]", "not json"])
def test_an_unreadable_file_is_no_outage(
    impl: LocalControlTouBase, tmp_path: Path, text: str
) -> None:
    saved_file(impl).write_text(text)
    restarted = boot(tmp_path)
    assert not restarted.data.heat_pump_down
    assert not restarted.heat_pump_unavailable()


# ---- the scada ----


@pytest.mark.parametrize("holds_contract", [True, False])
def test_the_scada_ends_a_held_contract_when_the_heat_pump_is_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, holds_contract: bool
) -> None:
    scada = make_app(WILLOW, heating_ops(tmp_path, WILLOW)).scada
    given_up: list[AllyGivesUp] = []
    monkeypatch.setattr(scada, "process_ally_gives_up", lambda src, payload: given_up.append(payload))
    monkeypatch.setattr(scada, "report_operating_status", lambda: None)
    if holds_contract:
        scada.contract_handler.latest_scada_hb = object()
    local_control = scada.layout.node(CoreNodeNames.local_control)
    scada.process_heat_pump_down(local_control, HeatPumpDown(Cause="the heat pump never ran"))
    if holds_contract:
        assert [g.Reason for g in given_up] == [DispatchRefusalReason.ServiceContractBroken]
        assert given_up[0].Cause == "the heat pump never ran"
    else:
        assert given_up == []
