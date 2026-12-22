"""The boiler backup monitor's verdict on boiler power, and what a House0
local control does with it: a cold house whose boiler does not fire leaves
InBackup for ColdOverride, and goes to ColdOverride rather than the boiler
until the boiler may be tried again."""

import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from gwproto.message import Message
from gwsproto.enums import (
    ChangeAquastatControl,
    ChangeHeatPumpControl,
    LocalControlTopState,
    LogLevel,
    TurnHpOnOff,
)
from gwsproto.named_types import FsmEvent, Glitch, SingleReading
from gwsproto.names.core.node_names import CoreNodeNames
from gwsproto.names.hydronic_spaceheat.channel_names import HydronicSpaceheatChannelNames as HCN

from actors.in_process_messages import HouseCold
from actors.local_control.house0.tou_base import BOILER_BACKUP_FAILED, LocalControlTouBase
from actors.local_control_loader import LocalControl
from actors.procedural.boiler_backup_monitor import BoilerBackupMonitor
from tests.actors.test_cold_handling import WILLOW, heating_ops, make_app

MIN = 60.0
FIRST = BoilerBackupMonitor.OIL_BOILER_FIRST_RUN_DEADLINE_MINUTES * MIN
RUN = BoilerBackupMonitor.OIL_BOILER_MIN_RUN_MINUTES * MIN
REST = BoilerBackupMonitor.OIL_BOILER_MAX_MINUTES_BETWEEN_RUNS * MIN
ON_W = BoilerBackupMonitor.OIL_BOILER_ON_THRESHOLD_W + 100
IDLE_W = BoilerBackupMonitor.OIL_BOILER_ON_THRESHOLD_W - 30


def make_monitor(channels: tuple[str, ...] = (HCN.oil_boiler_pwr,)) -> BoilerBackupMonitor:
    host = SimpleNamespace(
        layout=SimpleNamespace(data_channels=dict.fromkeys(channels)),
        channel_is_live=lambda name: True,
        log=lambda note: None,
    )
    return BoilerBackupMonitor(host=host)


@pytest.fixture
def monitor() -> BoilerBackupMonitor:
    """Idle boiler, watched from second 0."""
    m = make_monitor()
    m.process_power(IDLE_W, 0)
    m.start_watch(0)
    return m


def fire(m: BoilerBackupMonitor, start_s: float, duration_s: float) -> None:
    m.process_power(ON_W, start_s)
    m.process_power(IDLE_W, start_s + duration_s)


def test_a_boiler_that_never_fires_fails_at_the_first_run_deadline(monitor: BoilerBackupMonitor) -> None:
    assert not monitor.has_failed(FIRST - 1)
    assert not monitor.backup_failed(FIRST - 1)
    assert monitor.has_failed(FIRST)
    assert monitor.backup_failed(FIRST)


def test_short_peaks_do_not_add_up_to_a_proper_run(monitor: BoilerBackupMonitor) -> None:
    fire(monitor, 1 * MIN, 5)
    fire(monitor, 2 * MIN, RUN - 1)
    fire(monitor, 6 * MIN, RUN - 1)
    assert monitor.has_failed(FIRST)


def test_a_run_under_way_that_is_long_enough_counts(monitor: BoilerBackupMonitor) -> None:
    monitor.process_power(ON_W, FIRST - RUN)
    assert not monitor.has_failed(FIRST)


def test_a_run_too_short_at_the_deadline_fails(monitor: BoilerBackupMonitor) -> None:
    monitor.process_power(ON_W, FIRST - RUN + 1)
    assert monitor.has_failed(FIRST)


def test_a_boiler_that_has_worked_may_rest_then_fails(monitor: BoilerBackupMonitor) -> None:
    fire(monitor, 1 * MIN, RUN)
    end = 1 * MIN + RUN
    assert not monitor.has_failed(end + FIRST)
    fire(monitor, end + REST - 2 * MIN, 5)  # a short peak does not extend the rest
    assert not monitor.has_failed(end + REST - 1)
    assert monitor.has_failed(end + REST)


def test_a_new_watch_forgets_the_last_proper_run(monitor: BoilerBackupMonitor) -> None:
    fire(monitor, 1 * MIN, RUN)
    monitor.start_watch(20 * MIN)
    assert not monitor.has_failed(20 * MIN + FIRST - 1)
    assert monitor.has_failed(20 * MIN + FIRST)


def test_a_boiler_without_power_readings_is_held_to_the_first_run_deadline(
    monitor: BoilerBackupMonitor,
) -> None:
    monitor.host.channel_is_live = lambda name: False
    assert not monitor.has_failed(FIRST - 1)
    assert monitor.has_failed(FIRST)
    assert "readings are missing" in monitor.failure


def test_firing_stops_counting_when_the_readings_stop(monitor: BoilerBackupMonitor) -> None:
    monitor.process_power(ON_W, 1 * MIN)
    last_seen = 1 * MIN + RUN
    assert not monitor.has_failed(last_seen)
    monitor.host.channel_is_live = lambda name: False
    assert not monitor.has_failed(last_seen + REST - 1)
    assert monitor.has_failed(last_seen + REST)


def test_a_failure_lasts_until_the_retry(monitor: BoilerBackupMonitor) -> None:
    assert monitor.has_failed(FIRST)
    retry = FIRST + monitor.OIL_BOILER_RETRY_AFTER_HOURS * 3600
    assert monitor.backup_failed(retry - 1)
    assert not monitor.backup_failed(retry)


def test_no_verdict_at_a_layout_without_boiler_power() -> None:
    m = make_monitor(())
    assert not m.enabled
    m.start_watch(0)
    assert not m.has_failed(5 * REST)


# ---- the House0 local control ----


@pytest.fixture
def impl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LocalControlTouBase:
    """Willow's local control, its sends captured. The sim layout has no
    boiler power channel, so its monitor is enabled by hand."""
    app = make_app(WILLOW, heating_ops(tmp_path, WILLOW))
    lc = app.get_communicator_as_type(CoreNodeNames.local_control, LocalControl)
    assert lc is not None
    impl = lc._impl
    assert isinstance(impl, LocalControlTouBase)
    impl.sent = []
    impl._send_to = lambda dst, payload, src=None: impl.sent.append(payload)
    impl.boiler_backup_monitor.enabled = True
    return impl


def tell(impl: LocalControlTouBase, src: str, payload: object) -> None:
    impl.process_message(Message(Src=src, Dst=CoreNodeNames.local_control, Payload=payload))


def boiler_power(impl: LocalControlTouBase, watts: int) -> None:
    tell(
        impl,
        CoreNodeNames.asset_power_meter,
        SingleReading(
            ChannelName=HCN.oil_boiler_pwr, Value=watts, ScadaReadTimeUnixMs=int(time.time() * 1000)
        ),
    )


def failures(impl: LocalControlTouBase) -> list[Glitch]:
    return [p for p in impl.sent if isinstance(p, Glitch) and p.Summary == BOILER_BACKUP_FAILED]


def test_a_cold_house_with_a_dead_boiler_goes_to_cold_override_until_the_retry(
    impl: LocalControlTouBase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(impl, "is_onpeak", lambda: False)
    boiler_power(impl, IDLE_W)
    tell(impl, CoreNodeNames.cold_watch, HouseCold(Cause="zone1 cold"))
    assert impl.top_state == LocalControlTopState.InBackup

    started = impl.boiler_backup_monitor.watch_started_s
    assert started is not None
    impl.check_boiler_backup(started + FIRST - 1)
    assert impl.top_state == LocalControlTopState.InBackup
    assert failures(impl) == []

    impl.sent.clear()
    impl.check_boiler_backup(started + FIRST)
    assert impl.top_state == LocalControlTopState.ColdOverride
    override = impl.cold_override_node
    assert impl.command_node == override
    assert impl.layout.hp_boss.handle == f"{override.handle}.{impl.layout.hp_boss.name}"
    assert [g.Type for g in failures(impl)] == [LogLevel.Critical]
    commands = [
        (p.ToHandle.split(".")[-1], str(p.EventName))
        for p in impl.sent
        if isinstance(p, FsmEvent) and p.FromHandle == override.handle
    ]
    hp_boss = impl.layout.hp_boss.name
    assert commands[0] == (hp_boss, TurnHpOnOff.TurnOff.value)
    assert commands[-1] == (hp_boss, TurnHpOnOff.TurnOn.value)
    assert (impl.layout.hp_failsafe_relay.name, ChangeHeatPumpControl.SwitchToScada.value) in commands
    assert (impl.layout.aquastat_control_relay.name, ChangeAquastatControl.SwitchToScada.value) in commands
    assert impl.backup_failed()

    # Warm off-peak: back to Normal. Cold again before the retry: ColdOverride, not the boiler
    impl.trigger_zones_at_setpoint_offpeak()
    assert impl.top_state == LocalControlTopState.ColdOverride
    tell(impl, CoreNodeNames.cold_watch, HouseCold(Cause="zone1 cold"))
    assert impl.top_state == LocalControlTopState.ColdOverride

    # Once the retry is due, a cold house goes to the boiler again
    impl.trigger_zones_at_setpoint_offpeak()
    impl.boiler_backup_monitor.OIL_BOILER_RETRY_AFTER_HOURS = -1
    tell(impl, CoreNodeNames.cold_watch, HouseCold(Cause="zone1 cold"))
    assert impl.top_state == LocalControlTopState.InBackup


def test_a_warm_house_in_backup_lets_its_boiler_rest(impl: LocalControlTouBase) -> None:
    boiler_power(impl, IDLE_W)
    tell(impl, CoreNodeNames.cold_watch, HouseCold(Cause="zone1 cold"))
    started = impl.boiler_backup_monitor.watch_started_s
    assert started is not None
    impl.house_cold = False  # warm on-peak: InBackup holds
    impl.check_boiler_backup(started + 2 * REST)
    assert impl.top_state == LocalControlTopState.InBackup
    impl.house_cold = True
    impl.check_boiler_backup(started + 2 * REST + FIRST - 1)
    assert impl.top_state == LocalControlTopState.InBackup
    impl.check_boiler_backup(started + 2 * REST + FIRST)
    assert impl.top_state == LocalControlTopState.ColdOverride
