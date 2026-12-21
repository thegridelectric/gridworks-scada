"""The pico cycler counts a pico's heartbeat and its params post as the
pico being alive, not only its readings. A pico that boots after a rail
cycle heartbeats within seconds, while its first reading can be a capture
period away and the reboot wait is sixty seconds; a cycler that waits for
a reading cycles a booted pico again, three times to zombie (beech
sieg-btu, 2026-12-20 11:58 to 12:15: params posted 5 s after each cycle,
zombied anyway).

Runs over both sim fixtures with admin holding the tree."""

import uuid
from pathlib import Path

import pytest
from gwproto.message import Header, Message

from actors.pico_cycler import PicoCycler
from gwsproto.data_classes.sh_node import ShNode
from gwsproto.enums import (
    ActorClass,
    ChangeRelayState,
    PicoBoardVariant,
    PicoCyclerState,
    PicoResetCause,
    SinglePicoState,
)
from gwsproto.named_types import AsyncBtuParams, FsmEvent, PicoHeartbeat
from gwsproto.names.hydronic_spaceheat.node_names import HydronicSpaceheatNodeNames as HSNN
from scada_app import ScadaApp
from tests.actors.test_pico_cycler_command import PAIRS, cycler_under_admin
from tests.actors.test_pico_identity import tank_params

CONFIG = Path(__file__).parent.parent / "config"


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


def pico_actor(cycler: PicoCycler, actor_class: ActorClass) -> ShNode:
    for actor in cycler.pico_actors:
        if actor.actor_class == actor_class:
            return actor
    pytest.skip(f"no {actor_class} pico actor in this layout")


def btu_params(actor: ShNode, hw_uid: str) -> AsyncBtuParams:
    return AsyncBtuParams(
        HwUid=hw_uid,
        ActorNodeName=actor.name,
        ReadFlow=True,
        FlowChannelName="primary-flow",
        SendHz=False,
        ReadTemps=True,
        HotChannelName="hp-lwt",
        ColdChannelName="hp-ewt",
        ThermistorBeta=3977,
        ReadCt=False,
        CapturePeriodS=60,
        GallonsPerPulse=0.0009,
        AsyncCaptureDeltaCelsiusX100=20,
        AsyncCaptureDeltaGpmX100=10,
        PicoBoardVariant=PicoBoardVariant.PicoRaspberryWifi2040,
        MicropythonVersion="1.29.0",
        FirmwareCommit="9f4c1d2e7a8b0c3d5e6f70819a2b3c4d5e6f7081",
        MacAddress="28:cd:c1:0f:3a:20",
    )


def rebooting_with_flatlined(cycler: PicoCycler, actor: ShNode) -> str:
    """The cycler mid-cycle, waiting on this actor's pico."""
    pico = cycler.pico_by_actor[actor]
    cycler.state = PicoCyclerState.PicosRebooting
    cycler.trigger_id = str(uuid.uuid4())
    cycler.pico_states[pico] = SinglePicoState.Flatlined
    cycler.reboots[pico] = 1
    return pico


def deliver(cycler: PicoCycler, src: str, payload) -> None:
    cycler.process_message(
        Message(
            header=Header(Src=src, Dst=cycler.name, MessageType=payload.TypeName),
            Payload=payload,
        )
    )


def heartbeat(hw_uid: str) -> PicoHeartbeat:
    return PicoHeartbeat(HwUid=hw_uid, UptimeS=3, ResetCause=PicoResetCause.PowerOn)


def opens(sent: list) -> list[FsmEvent]:
    return [
        p for _, p in sent
        if isinstance(p, FsmEvent) and p.EventName == ChangeRelayState.OpenRelay
    ]


def test_a_heartbeat_confirms_the_reboot_without_a_reading(app: ScadaApp) -> None:
    cycler, sent = cycler_under_admin(app)
    actor = pico_actor(cycler, ActorClass.ApiTankModule)
    pico = rebooting_with_flatlined(cycler, actor)

    deliver(cycler, actor.name, heartbeat(pico))

    assert cycler.pico_state(pico) == SinglePicoState.Alive
    assert cycler.reboots[pico] == 0
    assert cycler.state == PicoCyclerState.PicosLive
    assert opens(sent) == []


def test_tank_module_params_confirm_the_reboot(app: ScadaApp) -> None:
    cycler, sent = cycler_under_admin(app)
    actor = pico_actor(cycler, ActorClass.ApiTankModule)
    pico = rebooting_with_flatlined(cycler, actor)
    params = tank_params(PicoBoardVariant.PicoWiznetEth2040).model_copy(
        update={"HwUid": pico, "ActorNodeName": actor.name}
    )

    deliver(cycler, actor.name, params)

    assert cycler.pico_state(pico) == SinglePicoState.Alive
    assert cycler.state == PicoCyclerState.PicosLive
    assert opens(sent) == []


def test_btu_params_confirm_the_reboot(app: ScadaApp) -> None:
    cycler, sent = cycler_under_admin(app)
    actor = pico_actor(cycler, ActorClass.ApiBtuMeter)
    pico = rebooting_with_flatlined(cycler, actor)
    params = btu_params(actor, pico)

    deliver(cycler, actor.name, params)

    assert cycler.pico_state(pico) == SinglePicoState.Alive
    assert cycler.state == PicoCyclerState.PicosLive
    assert opens(sent) == []


def test_a_heartbeat_keeps_waiting_for_the_other_flatlined_pico(app: ScadaApp) -> None:
    """Two picos flatlined, one heartbeats: the cycle waits on the other."""
    cycler, sent = cycler_under_admin(app)
    first, second = cycler.pico_actors[:2]
    first_pico = rebooting_with_flatlined(cycler, first)
    second_pico = cycler.pico_by_actor[second]
    cycler.pico_states[second_pico] = SinglePicoState.Flatlined

    deliver(cycler, first.name, heartbeat(first_pico))

    assert cycler.pico_state(first_pico) == SinglePicoState.Alive
    assert cycler.pico_state(second_pico) == SinglePicoState.Flatlined
    assert cycler.state == PicoCyclerState.PicosRebooting
    assert opens(sent) == []


def test_a_heartbeat_from_a_node_that_is_not_a_pico_actor_changes_nothing(app: ScadaApp) -> None:
    cycler, sent = cycler_under_admin(app)
    actor = pico_actor(cycler, ActorClass.ApiTankModule)
    pico = rebooting_with_flatlined(cycler, actor)

    deliver(cycler, HSNN.five_v_boss, heartbeat(pico))

    assert cycler.pico_state(pico) == SinglePicoState.Flatlined
    assert cycler.state == PicoCyclerState.PicosRebooting
