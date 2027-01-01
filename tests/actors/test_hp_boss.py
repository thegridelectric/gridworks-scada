"""hp-boss, the heat pump's command node, in every layout: its place in every
command tree, both start strategies (StratProtect: TurnOn waits on SiegLoopReady; otherwise:
TurnOn closes the call relay now), a stale boss changing nothing, and admin
turning the heat pump on and off through hp-boss rather than by addressing the
relay itself."""

import time
import uuid
from pathlib import Path

import pytest

from actors.hp_boss import HpBoss
from actors.sieg_loop.strategy import SiegLoopReady, selected_strategy
from gwproto import Message
from gwproto.message import Header
from actors import command_reply
from actors.in_process_messages import MachineStateSubscribe
from gwsproto.enums import (
    ChangeRelayState,
    FsmReportType,
    HpBossState,
    LogLevel,
    MainAutoEvent,
    RelayClosedOrOpen,
    ScadaCmdRefusalReason,
    SiegLoopStrategy,
    SpruceHackHpState,
    TurnHpOnOff,
)
from gwsproto.named_types import (
    AdminDispatch,
    AdminReleaseControl,
    DispatchNack,
    FsmAtomicReport,
    FsmEvent,
    FsmFullReport,
    Glitch,
    NewCommandTree,
    SingleMachineState,
    WakeUp,
)
from gwsproto.names.core.node_names import CoreNodeNames
from gwsproto.names.hydronic_spaceheat.node_names import HydronicSpaceheatNodeNames as HSNN
from gwsproto.names.house0.node_names import House0NodeNames
from scada_app import ScadaApp
from tests.utils.scada_live_test_helper import ops_word_with

CONFIG = Path(__file__).parent.parent / "config"
PAIRS = {
    "nolan": ("gw.nolan.layout.json", "gw.nolan.operational.params.json"),
    "house0-willow": ("gw.house0.willow.layout.json", "gw.house0.willow.operational.params.json"),
    "house0-orange": ("gw.house0.orange.layout.json", "gw.house0.orange.operational.params.json"),
    "house0-no-sieg-hazel": ("gw.house0.no.sieg.hazel.layout.json", "gw.house0.no.sieg.hazel.operational.params.json"),
}


@pytest.fixture(params=sorted(PAIRS))
def app(request: pytest.FixtureRequest) -> ScadaApp:
    layout, ops = PAIRS[request.param]
    settings = ScadaApp.get_settings()
    settings.paths.hardware_layout = CONFIG / layout
    settings.paths.operational_params = CONFIG / ops
    settings.paths.mkdirs()
    scada_app = ScadaApp(app_settings=settings)
    scada_app.instantiate()
    return scada_app


def capture(actor) -> list:
    sent: list = []
    actor._send_to = lambda dst, payload, src=None: sent.append((dst.name, payload))
    return sent


def app_pair(app: ScadaApp) -> str:
    """The PAIRS key the app was built from, by its layout file name."""
    layout_name = Path(app.settings.paths.hardware_layout).name
    return next(k for k, (layout, _) in PAIRS.items() if layout == layout_name)


def hp_boss_actor(app: ScadaApp) -> HpBoss:
    actor = app.get_communicator_as_type(HSNN.hp_boss, HpBoss)
    assert actor is not None, "hp-boss actor is constructed in every layout"
    return actor


def turn(from_handle: str, to_handle: str, name: TurnHpOnOff) -> FsmEvent:
    return FsmEvent(
        FromHandle=from_handle,
        ToHandle=to_handle,
        EventType=TurnHpOnOff.enum_name(),
        EventName=name,
        SendTimeUnixMs=int(time.time() * 1000),
        TriggerId=str(uuid.uuid4()),
    )


def deliver(actor: HpBoss, src: str, payload) -> None:
    actor.process_message(
        Message(
            header=Header(Src=src, Dst=actor.name, MessageType=payload.TypeName),
            Payload=payload,
        )
    )


def relay_events(sent: list) -> list[tuple[str, str, str]]:
    """(FromHandle, ToHandle, EventName) of every relay command sent."""
    return [
        (p.FromHandle, p.ToHandle, p.EventName)
        for _, p in sent
        if isinstance(p, FsmEvent) and p.EventType == ChangeRelayState.enum_name()
    ]


def call_relay_events(sent: list, relay) -> list[tuple[str, str, str]]:
    """The commands to the call relay alone: on a plant with a secondary
    pump, hp-boss also commands the pump."""
    return [e for e in relay_events(sent) if e[1] == relay.handle]


def reported_states(sent: list) -> list[str]:
    return [p.State for _, p in sent if isinstance(p, SingleMachineState)]


def full_reports(sent: list) -> list[tuple[str, FsmFullReport]]:
    return [(d, p) for d, p in sent if isinstance(p, FsmFullReport)]


def relay_report(relay, cmd: FsmEvent) -> FsmFullReport:
    """The call relay's full report of a taken command, one atomic under its id."""
    return FsmFullReport(
        FromName=relay.name,
        TriggerId=cmd.TriggerId,
        AtomicList=[
            FsmAtomicReport(
                MachineHandle=relay.handle,
                StateEnum=RelayClosedOrOpen.enum_name(),
                ReportType=FsmReportType.Event,
                EventEnum=cmd.EventType,
                Event=cmd.EventName,
                FromState=RelayClosedOrOpen.RelayClosed,
                ToState=RelayClosedOrOpen.RelayOpen,
                UnixTimeMs=int(time.time() * 1000),
                TriggerId=cmd.TriggerId,
            )
        ],
    )


@pytest.mark.parametrize("boss", ["admin", "local_control", "leaf_ally"])
def test_hp_boss_in_every_tree(app: ScadaApp, boss: str) -> None:
    """Whatever boss the scada hands the tree to, hp-boss sits directly under
    it and the call relay reports to hp-boss; the loop pair rides in every
    layout that has the loop."""
    scada = app.scada
    capture(scada)
    boss_node = getattr(scada, boss)
    scada.set_command_tree(boss_node)
    hp_boss = scada.layout.hp_boss
    relay = scada.layout.hp_scada_ops_relay
    assert hp_boss.handle == f"{boss_node.handle}.{HSNN.hp_boss}"
    assert relay.handle == f"{hp_boss.handle}.{HSNN.hp_scada_ops_relay}"
    sieg_loop = scada.layout.node(House0NodeNames.sieg_loop, None)
    if sieg_loop is not None:
        assert sieg_loop.handle == f"{boss_node.handle}.{House0NodeNames.sieg_loop}"
        for name in (House0NodeNames.hp_loop_on_off, House0NodeNames.hp_loop_keep_send):
            assert scada.layout.node(name).handle == f"{sieg_loop.handle}.{name}"
    if scada.layout.has_secondary_pump:
        pump = scada.layout.secondary_pump_relay
        assert pump.handle == f"{hp_boss.handle}.{HSNN.secondary_pump_relay}"
    if scada.layout.is_house0_no_sieg:
        hack = scada.layout.secondary_pump_hack_relay
        assert hack.handle == f"{hp_boss.handle}.{House0NodeNames.secondary_pump_hack_relay}"
    assert scada.hp_boss is hp_boss


def test_hp_boss_boots_on_and_reports_it(app: ScadaApp) -> None:
    """Out of Standby the boss starts HpOn, commands the call relay closed
    so the relay holds that posture, and says so at start: the first
    snapshot carries hp.boss.state. A heat pump running when the scada
    stopped is still running when it starts (jm/beech-hack)."""
    actor = hp_boss_actor(app)
    assert not actor.ops.Standby
    sent = capture(actor)
    actor.start()
    relay = app.scada.layout.hp_scada_ops_relay
    assert actor.state == HpBossState.HpOn
    assert reported_states(sent) == [HpBossState.HpOn]
    assert relay_events(sent)[0] == (actor.node.handle, relay.handle, ChangeRelayState.CloseRelay)
    assert [dst for dst, _ in sent][:2] == [relay.name, actor.primary_scada.name]
    if app.scada.layout.has_secondary_pump:
        # The pump runs until hp-watch says the unit is off: on at boot,
        # and the hack relay with it where the layout has one.
        pumps = pump_relays(app)
        assert relay_events(sent)[1:] == [
            (actor.node.handle, p.handle, ChangeRelayState.CloseRelay) for p in pumps
        ]
        assert [
            p.NodeName for _, p in sent if isinstance(p, MachineStateSubscribe)
        ] == [HSNN.hp_watch]
    else:
        assert len(relay_events(sent)) == 1


def test_hp_boss_boots_off_in_standby(app: ScadaApp, tmp_path: Path) -> None:
    """In Standby the boss starts HpOff with the call relay open."""
    layout, ops = PAIRS[app_pair(app)]
    standby_ops = ops_word_with(
        CONFIG / ops, tmp_path / ops, standby=True, sieg_loop_strategy=SiegLoopStrategy.HoldFullSend
    )
    settings = ScadaApp.get_settings()
    settings.paths.hardware_layout = CONFIG / layout
    settings.paths.operational_params = standby_ops
    settings.paths.mkdirs()
    standby_app = ScadaApp(app_settings=settings)
    standby_app.instantiate()
    actor = hp_boss_actor(standby_app)
    assert actor.ops.Standby
    sent = capture(actor)
    actor.start()
    relay = standby_app.scada.layout.hp_scada_ops_relay
    assert actor.state == HpBossState.HpOff
    assert reported_states(sent) == [HpBossState.HpOff]
    assert relay_events(sent)[0] == (actor.node.handle, relay.handle, ChangeRelayState.OpenRelay)


def hp_watch_says(actor: HpBoss, state: SpruceHackHpState) -> None:
    deliver(
        actor,
        HSNN.hp_watch,
        SingleMachineState(
            MachineHandle=HSNN.hp_watch,
            StateEnum=SpruceHackHpState.enum_name(),
            State=state,
            UnixMs=int(time.time() * 1000),
        ),
    )


def pump_events(sent: list, pump) -> list[str]:
    return [e for _, to, e in relay_events(sent) if to == pump.handle]


def pump_relays(app: ScadaApp) -> list:
    """The pump relay and, on a gw.house0.no.sieg layout, the hack relay
    whose contacts the pump's feed still passes through."""
    layout = app.scada.layout
    relays = [layout.secondary_pump_relay]
    if layout.is_house0_no_sieg:
        relays.append(layout.secondary_pump_hack_relay)
    return relays


def test_the_secondary_pump_follows_the_sensed_heat_pump_not_the_call(app: ScadaApp) -> None:
    """Where the plant has a secondary pump, hp-boss runs it on hp-watch
    alone: on while the watch senses the unit running and while it does
    not know, off while it senses the unit off. The call changes nothing:
    the pump stays off through a call the unit has not answered and stays
    on after the call opens until the unit is sensed off. A command goes
    out only when what is wanted changes."""
    if not app.scada.layout.has_secondary_pump:
        pytest.skip("no secondary pump in this plant")
    scada = app.scada
    capture(scada)
    scada.set_command_tree(scada.local_control)
    actor = hp_boss_actor(app)
    pump = scada.layout.secondary_pump_relay
    sent = capture(actor)
    actor.start()
    assert pump_events(sent, pump) == [ChangeRelayState.CloseRelay]  # Unknown: on
    sent.clear()
    hp_watch_says(actor, SpruceHackHpState.HpDetectedOff)
    assert pump_events(sent, pump) == [ChangeRelayState.OpenRelay]  # unit off
    sent.clear()
    boss = scada.local_control
    deliver(actor, boss.name, turn(boss.handle, actor.node.handle, TurnHpOnOff.TurnOn))
    assert actor.state == HpBossState.HpOn
    assert pump_events(sent, pump) == []  # called, unit still sensed off: nothing
    hp_watch_says(actor, SpruceHackHpState.HpDetectedOn)
    assert pump_events(sent, pump) == [ChangeRelayState.CloseRelay]  # power up: on
    sent.clear()
    deliver(actor, boss.name, turn(boss.handle, actor.node.handle, TurnHpOnOff.TurnOff))
    assert actor.state == HpBossState.HpOff
    assert pump_events(sent, pump) == []  # call open, unit still running: nothing
    hp_watch_says(actor, SpruceHackHpState.HpDetectedOff)
    assert pump_events(sent, pump) == [ChangeRelayState.OpenRelay]  # power down: off
    sent.clear()
    hp_watch_says(actor, SpruceHackHpState.Unknown)
    assert pump_events(sent, pump) == [ChangeRelayState.CloseRelay]
    assert all(
        isinstance(p, FsmEvent) and p.FromHandle == actor.node.handle and p.TriggerId != actor.trigger_id
        for dst, p in sent if dst == pump.name
    )


def test_the_secondary_pump_hack_relay_is_energized_iff_the_pump_is(app: ScadaApp) -> None:
    """On a gw.house0.no.sieg layout the pump's feed still passes through the
    contacts of secondary-pump-hack-relay, so hp-boss sends it every command
    the pump relay gets, each under its own id."""
    if not app.scada.layout.is_house0_no_sieg:
        pytest.skip("no hack relay in this plant")
    scada = app.scada
    capture(scada)
    scada.set_command_tree(scada.local_control)
    actor = hp_boss_actor(app)
    pump, hack = pump_relays(app)
    assert hack.handle == f"{actor.node.handle}.{House0NodeNames.secondary_pump_hack_relay}"
    sent = capture(actor)
    actor.start()
    for state in (
        SpruceHackHpState.HpDetectedOff,
        SpruceHackHpState.HpDetectedOn,
        SpruceHackHpState.HpDetectedOff,
        SpruceHackHpState.Unknown,
    ):
        hp_watch_says(actor, state)
    assert pump_events(sent, pump) == [
        ChangeRelayState.CloseRelay, ChangeRelayState.OpenRelay, ChangeRelayState.CloseRelay,
        ChangeRelayState.OpenRelay, ChangeRelayState.CloseRelay,
    ]
    assert pump_events(sent, hack) == pump_events(sent, pump)
    ids = [p.TriggerId for dst, p in sent if isinstance(p, FsmEvent) and dst in (pump.name, hack.name)]
    assert len(ids) == len(set(ids)) == 10


def test_the_pumps_report_goes_to_the_scada_as_it_is(app: ScadaApp) -> None:
    """The pump relay (and the hack relay with it) reports to hp-boss, its
    commander; hp-boss passes the report on unchanged rather than folding it
    into a call command."""
    if not app.scada.layout.has_secondary_pump:
        pytest.skip("no secondary pump in this plant")
    actor = hp_boss_actor(app)
    sent = capture(actor)
    actor.start()
    cmds = {pump.name: next(p for dst, p in sent if dst == pump.name) for pump in pump_relays(app)}
    for pump in pump_relays(app):
        sent.clear()
        report = relay_report(pump, cmds[pump.name])
        deliver(actor, pump.name, report)
        assert full_reports(sent) == [(actor.primary_scada.name, report)]
        assert actor.trigger_id is not None  # the call command's record is untouched


def test_turn_off_opens_call_relay_from_hp_boss(app: ScadaApp) -> None:
    scada = app.scada
    capture(scada)
    scada.set_command_tree(scada.local_control)
    actor = hp_boss_actor(app)
    sent = capture(actor)
    boss = scada.local_control
    deliver(actor, boss.name, turn(boss.handle, actor.node.handle, TurnHpOnOff.TurnOff))
    relay = scada.layout.hp_scada_ops_relay
    assert call_relay_events(sent, relay) == [
        (actor.node.handle, relay.handle, ChangeRelayState.OpenRelay)
    ]
    assert actor.state == HpBossState.HpOff
    assert reported_states(sent) == [HpBossState.HpOff]
    [(_, cmd)] = [(d, p) for d, p in sent if isinstance(p, FsmEvent) and d == relay.name]
    assert cmd.TriggerId == actor.trigger_id, "the relay command rides under the boss's command id"
    assert full_reports(sent) == []

    deliver(actor, relay.name, relay_report(relay, cmd))
    [(dst, report)] = full_reports(sent)
    assert dst == CoreNodeNames.primary_scada
    assert report.TriggerId == cmd.TriggerId
    assert [a.MachineHandle for a in report.AtomicList] == [actor.node.handle, relay.handle]
    own = report.AtomicList[0]
    assert (own.Event, own.FromState, own.ToState) == (TurnHpOnOff.TurnOff, HpBossState.HpOff, HpBossState.HpOff)
    assert actor.trigger_id is None


def test_the_relays_nack_is_an_error_glitch(app: ScadaApp) -> None:
    scada = app.scada
    capture(scada)
    scada.set_command_tree(scada.local_control)
    actor = hp_boss_actor(app)
    sent = capture(actor)
    relay = scada.layout.hp_scada_ops_relay
    deliver(actor, relay.name, command_reply.nack(relay.handle, actor.node.handle, str(uuid.uuid4()), ScadaCmdRefusalReason.NotMyBoss))
    [(dst, glitch)] = [(d, p) for d, p in sent if isinstance(p, Glitch)]
    assert (dst, glitch.Type, glitch.Summary) == (CoreNodeNames.ltn, LogLevel.Error, "relay_nack")


@pytest.mark.asyncio
async def test_turn_on_follows_the_layout_strategy(app: ScadaApp) -> None:
    """No loop, or HoldFullSend: TurnOn closes the call relay now and reports
    HpOn. StratProtect: TurnOn reports PreparingToTurnOn and the relay closes
    only when the loop says ready."""
    scada = app.scada
    capture(scada)
    scada.set_command_tree(scada.local_control)
    actor = hp_boss_actor(app)
    actor.state = HpBossState.HpOff
    sent = capture(actor)
    boss = scada.local_control
    relay = scada.layout.hp_scada_ops_relay
    deliver(actor, boss.name, turn(boss.handle, actor.node.handle, TurnHpOnOff.TurnOn))
    close = (actor.node.handle, relay.handle, ChangeRelayState.CloseRelay)
    if scada.layout.has_sieg_loop and selected_strategy(actor.ops) is SiegLoopStrategy.StratProtect:
        assert call_relay_events(sent, relay) == []
        assert actor.state == HpBossState.PreparingToTurnOn
        assert reported_states(sent) == [HpBossState.PreparingToTurnOn]
        deliver(actor, House0NodeNames.sieg_loop, SiegLoopReady())
        assert call_relay_events(sent, relay) == [close]
        assert actor.state == HpBossState.HpOn
        assert reported_states(sent) == [
            HpBossState.PreparingToTurnOn,
            HpBossState.HpOn,
        ]
    else:
        assert call_relay_events(sent, relay) == [close]
        assert actor.state == HpBossState.HpOn
        assert reported_states(sent) == [HpBossState.HpOn]


def test_stale_boss_command_changes_nothing(app: ScadaApp) -> None:
    """The tree is under local-control; a well-formed command from admin
    (admin -> admin.hp-boss passes the FsmEvent axiom) is not addressed to
    hp-boss's current handle, so nothing moves and no state is reported."""
    scada = app.scada
    capture(scada)
    scada.set_command_tree(scada.local_control)
    actor = hp_boss_actor(app)
    actor.state = HpBossState.HpOn
    sent = capture(actor)
    stale = turn(CoreNodeNames.admin, f"{CoreNodeNames.admin}.{HSNN.hp_boss}", TurnHpOnOff.TurnOff)
    deliver(actor, CoreNodeNames.admin, stale)
    assert relay_events(sent) == []
    assert reported_states(sent) == []
    assert actor.state == HpBossState.HpOn


def test_mis_sendered_turn_on_does_not_actuate(app: ScadaApp) -> None:
    """Admin holds the tree; a TurnOn to hp-boss's live handle claiming
    admin in FromHandle arrives from the pico-cycler. hp-boss used to log
    the mismatch and act anyway; now it stops: no relay command, no state
    report, state unchanged."""
    scada = app.scada
    capture(scada)
    scada.auto_trigger(MainAutoEvent.AutoGoesDormant)
    actor = hp_boss_actor(app)
    assert actor.node.handle == f"{CoreNodeNames.admin}.{HSNN.hp_boss}"
    assert actor.state == HpBossState.HpOff
    sent = capture(actor)
    deliver(actor, HSNN.pico_cycler, turn(CoreNodeNames.admin, actor.node.handle, TurnHpOnOff.TurnOn))
    assert relay_events(sent) == []
    assert reported_states(sent) == []
    assert actor.state == HpBossState.HpOff


def admin_turn(name: TurnHpOnOff) -> AdminDispatch:
    """The admin client's wire shape: it addresses hp-boss under admin."""
    return AdminDispatch(
        DispatchTrigger=turn(CoreNodeNames.admin, f"{CoreNodeNames.admin}.{HSNN.hp_boss}", name),
        TimeoutSeconds=120,
    )


@pytest.mark.asyncio
async def test_admin_turns_heat_pump_on_and_off_through_hp_boss(app: ScadaApp) -> None:
    """Admin wakes the scada, the tree moves under admin, and each dispatch
    reaches hp-boss itself, which commands the call relay at the relay's
    handle under admin.hp-boss."""
    scada = app.scada
    capture(scada)
    actor = hp_boss_actor(app)
    actor.state = HpBossState.HpOn
    sent = capture(actor)
    relay = scada.layout.hp_scada_ops_relay

    scada.process_admin_dispatch(scada.admin, admin_turn(TurnHpOnOff.TurnOff))
    hp_boss_handle = f"{CoreNodeNames.admin}.{HSNN.hp_boss}"
    assert actor.node.handle == hp_boss_handle
    assert relay.handle == f"{hp_boss_handle}.{HSNN.hp_scada_ops_relay}"
    assert relay_events(sent)[0] == (hp_boss_handle, relay.handle, ChangeRelayState.OpenRelay)
    if scada.layout.has_secondary_pump:
        # The pump stays hp-boss's under admin and takes nothing from the call.
        pump = scada.layout.secondary_pump_relay
        assert pump.handle == f"{hp_boss_handle}.{HSNN.secondary_pump_relay}"
    if scada.layout.is_house0_no_sieg:
        hack = scada.layout.secondary_pump_hack_relay
        assert hack.handle == f"{hp_boss_handle}.{House0NodeNames.secondary_pump_hack_relay}"
    assert len(relay_events(sent)) == 1
    assert actor.state == HpBossState.HpOff

    sent.clear()
    scada.process_admin_dispatch(scada.admin, admin_turn(TurnHpOnOff.TurnOn))
    if scada.layout.has_sieg_loop and selected_strategy(actor.ops) is SiegLoopStrategy.StratProtect:
        assert actor.state == HpBossState.PreparingToTurnOn
        deliver(actor, House0NodeNames.sieg_loop, SiegLoopReady())
    assert [e for e in relay_events(sent) if e[1] == relay.handle] == [
        (hp_boss_handle, relay.handle, ChangeRelayState.CloseRelay)
    ]
    assert actor.state == HpBossState.HpOn
    scada.admin_times_out()


# ----------------------------------------------------------------------
# Admin takes the secondary pump
# ----------------------------------------------------------------------


def admin_relay_dispatch(relay, event_name: ChangeRelayState) -> AdminDispatch:
    """The admin client's wire shape for a relay row: the relay under admin."""
    return AdminDispatch(
        DispatchTrigger=FsmEvent(
            FromHandle=CoreNodeNames.admin,
            ToHandle=f"{CoreNodeNames.admin}.{relay.Name}",
            EventType=ChangeRelayState.enum_name(),
            EventName=event_name,
            SendTimeUnixMs=int(time.time() * 1000),
            TriggerId=str(uuid.uuid4()),
        ),
        TimeoutSeconds=120,
    )


def hp_boss_reported(app: ScadaApp, state: HpBossState) -> None:
    """hp-boss's last reported state, as the scada's latest-state list has it."""
    app.scada._data.latest_machine_state[HSNN.hp_boss] = SingleMachineState(
        MachineHandle=app.scada.layout.hp_boss.handle,
        StateEnum=HpBossState.enum_name(),
        State=state,
        UnixMs=int(time.time() * 1000),
    )


def nacks_to_admin(sent: list) -> list[DispatchNack]:
    return [p for d, p in sent if d == CoreNodeNames.admin and isinstance(p, DispatchNack)]


def test_capabilities_flag_the_relays_admin_may_take(app: ScadaApp) -> None:
    """The secondary pump, and on gw.house0.no.sieg the hack relay, are
    listed with an interface while under hp-boss, flagged AdminMayTake;
    the call relay has none, and nothing else is flagged."""
    layout = app.scada.layout
    caps = app.scada.control_capabilities
    interfaces = {i.ActorName: i for i in caps.CommandInterfaces}
    expected = {r.Name for r in pump_relays(app)} if layout.has_secondary_pump else set()
    assert {n for n, i in interfaces.items() if i.AdminMayTake} == expected
    assert HSNN.hp_scada_ops_relay not in interfaces
    for name in expected:
        assert interfaces[name].EventType == ChangeRelayState.enum_name()
        assert layout.node(name).handle.startswith(f"{layout.hp_boss.handle}.")


@pytest.mark.asyncio
async def test_admin_takes_the_pump_only_with_the_heat_pump_off(app: ScadaApp) -> None:
    """A relay event to the pump under admin asks for the move. With hp-boss
    last reported HpOn the scada nacks it Busy and the pump stays under
    hp-boss; with HpOff the pump's handle moves to admin.<name>, the tree is
    published and the event goes on to the relay. The hack relay, where the
    layout has one, moves on its own event."""
    if not app.scada.layout.has_secondary_pump:
        pytest.skip("no secondary pump in this plant")
    scada = app.scada
    sent = capture(scada)
    hp_boss_handle = f"{CoreNodeNames.admin}.{HSNN.hp_boss}"
    hp_boss_reported(app, HpBossState.HpOn)
    for relay in pump_relays(app):
        dispatch = admin_relay_dispatch(relay, ChangeRelayState.CloseRelay)
        scada.process_admin_dispatch(scada.admin, dispatch)
        assert relay.handle == f"{hp_boss_handle}.{relay.Name}"
        nack = nacks_to_admin(sent)[-1]
        assert (nack.TriggerId, nack.Reason) == (dispatch.DispatchTrigger.TriggerId, ScadaCmdRefusalReason.Busy)
    sent.clear()
    hp_boss_reported(app, HpBossState.HpOff)
    for relay in pump_relays(app):
        scada.process_admin_dispatch(scada.admin, admin_relay_dispatch(relay, ChangeRelayState.CloseRelay))
        assert relay.handle == f"{CoreNodeNames.admin}.{relay.Name}"
        trees = [p for d, p in sent if isinstance(p, NewCommandTree)]
        assert {n.Handle for n in trees[-1].ShNodes if n.Name == relay.Name} == {relay.handle}
    assert nacks_to_admin(sent) == []
    assert scada.layout.hp_scada_ops_relay.handle == f"{hp_boss_handle}.{HSNN.hp_scada_ops_relay}"
    # A second event to the taken relay is forwarded as it is.
    scada.process_admin_dispatch(scada.admin, admin_relay_dispatch(pump_relays(app)[0], ChangeRelayState.OpenRelay))
    assert nacks_to_admin(sent) == []
    scada.admin_times_out()


@pytest.mark.asyncio
async def test_hp_boss_refuses_turn_on_and_leaves_the_pump_alone_while_admin_has_it(app: ScadaApp) -> None:
    """With the pump taken, a TurnOn that reaches hp-boss is nacked Busy
    (the heat pump runs only with hp-boss driving the pump from the watch),
    TurnOff is taken as always, and hp-watch's state changes command the
    pump nothing. The scada hands the pump back ahead of admin's own
    TurnOn, so the refusal is hp-boss's guard, reached here directly."""
    if not app.scada.layout.has_secondary_pump:
        pytest.skip("no secondary pump in this plant")
    scada = app.scada
    capture(scada)
    actor = hp_boss_actor(app)
    hp_boss_reported(app, HpBossState.HpOff)
    scada.process_admin_dispatch(scada.admin, admin_relay_dispatch(scada.layout.secondary_pump_relay, ChangeRelayState.CloseRelay))
    assert not actor.pump_is_mine()
    sent = capture(actor)
    deliver(actor, CoreNodeNames.admin, turn(CoreNodeNames.admin, actor.node.handle, TurnHpOnOff.TurnOn))
    assert actor.state == HpBossState.HpOff
    assert relay_events(sent) == []
    nack = nacks_to_admin(sent)[-1]
    assert nack.Reason == ScadaCmdRefusalReason.Busy
    for state in (SpruceHackHpState.HpDetectedOn, SpruceHackHpState.HpDetectedOff, SpruceHackHpState.Unknown):
        hp_watch_says(actor, state)
    assert relay_events(sent) == []
    sent.clear()
    scada.process_admin_dispatch(scada.admin, admin_turn(TurnHpOnOff.TurnOff))
    assert nacks_to_admin(sent) == []
    assert actor.state == HpBossState.HpOff
    scada.admin_times_out()


@pytest.mark.asyncio
async def test_admin_turn_on_returns_the_pump_and_starts_the_heat_pump(app: ScadaApp) -> None:
    """Admin's TurnOn to hp-boss while admin has the pump hands it back:
    every taken relay goes under hp-boss again, the tree is published,
    hp-boss gets WakeUp and re-enforces the pump from the watch, and then
    takes the TurnOn. A TurnOff hands nothing back."""
    if not app.scada.layout.has_secondary_pump:
        pytest.skip("no secondary pump in this plant")
    scada = app.scada
    scada_sent = capture(scada)
    actor = hp_boss_actor(app)
    hp_boss_reported(app, HpBossState.HpOff)
    for relay in pump_relays(app):
        scada.process_admin_dispatch(scada.admin, admin_relay_dispatch(relay, ChangeRelayState.CloseRelay))
    assert not actor.pump_is_mine()
    scada_sent.clear()
    scada.process_admin_dispatch(scada.admin, admin_turn(TurnHpOnOff.TurnOff))
    assert not actor.pump_is_mine()
    assert [p for d, p in scada_sent if d == HSNN.hp_boss and isinstance(p, WakeUp)] == []
    sent = capture(actor)
    hp_watch_says(actor, SpruceHackHpState.HpDetectedOff)
    actor.pump_on = True
    scada.process_admin_dispatch(scada.admin, admin_turn(TurnHpOnOff.TurnOn))
    for relay in pump_relays(app):
        assert relay.handle == f"{actor.node.handle}.{relay.Name}"
    assert actor.pump_is_mine()
    trees = [p for d, p in scada_sent if isinstance(p, NewCommandTree)]
    assert {n.Handle for n in trees[-1].ShNodes if n.Name in {r.Name for r in pump_relays(app)}} == {
        r.handle for r in pump_relays(app)
    }
    wake_ups = [p for d, p in scada_sent if d == HSNN.hp_boss and isinstance(p, WakeUp)]
    assert len(wake_ups) == 1
    deliver(actor, scada.name, wake_ups[0])
    for relay in pump_relays(app):
        assert pump_events(sent, relay) == [ChangeRelayState.OpenRelay]
    assert nacks_to_admin(sent) == []
    assert actor.state in (HpBossState.HpOn, HpBossState.PreparingToTurnOn)
    scada.admin_times_out()


@pytest.mark.asyncio
async def test_release_returns_the_pump_and_hp_boss_re_enforces_it(app: ScadaApp) -> None:
    """Admin's release rebuilds the tree, which puts the pump back under
    hp-boss, and the scada sends hp-boss WakeUp; hp-boss then commands the
    pump from the watch's current state whatever admin left it at, and
    takes TurnOn again."""
    if not app.scada.layout.has_secondary_pump:
        pytest.skip("no secondary pump in this plant")
    scada = app.scada
    scada_sent = capture(scada)
    actor = hp_boss_actor(app)
    hp_boss_reported(app, HpBossState.HpOff)
    for relay in pump_relays(app):
        scada.process_admin_dispatch(scada.admin, admin_relay_dispatch(relay, ChangeRelayState.CloseRelay))
    assert not actor.pump_is_mine()
    sent = capture(actor)
    hp_watch_says(actor, SpruceHackHpState.HpDetectedOff)
    actor.pump_on = True  # what hp-boss last commanded before the hold
    scada.process_admin_release_control(scada.admin, AdminReleaseControl())
    for relay in pump_relays(app):
        assert relay.handle == f"{actor.node.handle}.{relay.Name}"
    assert actor.pump_is_mine()
    wake_ups = [p for d, p in scada_sent if d == HSNN.hp_boss and isinstance(p, WakeUp)]
    assert len(wake_ups) == 1
    deliver(actor, scada.name, wake_ups[0])
    for relay in pump_relays(app):
        assert pump_events(sent, relay) == [ChangeRelayState.OpenRelay]
    sent.clear()
    boss = scada.local_control
    deliver(actor, boss.name, turn(boss.handle, actor.node.handle, TurnHpOnOff.TurnOn))
    assert nacks_to_admin(sent) == []
    assert actor.state in (HpBossState.HpOn, HpBossState.PreparingToTurnOn)


@pytest.mark.asyncio
async def test_the_sieg_ready_timeout_reports_turn_off(app: ScadaApp, monkeypatch: pytest.MonkeyPatch) -> None:
    """StratProtect: two minutes without SiegLoopReady, hp-boss opens the
    call relay and goes HpOff under a command of its own, reported as a
    TurnOff event so the atomic passes the report axiom."""
    import actors.hp_boss.hp_boss as hp_boss_module

    scada = app.scada
    capture(scada)
    scada.set_command_tree(scada.local_control)
    actor = hp_boss_actor(app)
    if not (scada.layout.has_sieg_loop and selected_strategy(actor.ops) is SiegLoopStrategy.StratProtect):
        pytest.skip("the timeout exists only under StratProtect")
    actor.state = HpBossState.HpOff
    sent = capture(actor)
    boss = scada.local_control
    deliver(actor, boss.name, turn(boss.handle, actor.node.handle, TurnHpOnOff.TurnOn))
    assert actor.state == HpBossState.PreparingToTurnOn

    async def no_wait(seconds: float) -> None:
        return None

    monkeypatch.setattr(hp_boss_module.asyncio, "sleep", no_wait)
    await actor._waiting_to_turn_on()
    assert actor.state == HpBossState.HpOff
    assert reported_states(sent)[-1] == HpBossState.HpOff
    own = actor.fsm_reports[-1]
    assert (own.ReportType, own.EventEnum, own.Event, own.FromState, own.ToState) == (
        FsmReportType.Event,
        TurnHpOnOff.enum_name(),
        TurnHpOnOff.TurnOff,
        HpBossState.PreparingToTurnOn,
        HpBossState.HpOff,
    )
