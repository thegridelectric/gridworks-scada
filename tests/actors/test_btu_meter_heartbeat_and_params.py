"""The BTU meter actor's side of the pico's heartbeat and of async.btu.params
120: a heartbeat from the layout's pico is heard, and a params post is
answered with the layout's flow, thermistor and CT settings, leaving out
every setting the component does not have."""

import asyncio
import json
import uuid
from pathlib import Path

from actors.api_btu_meter import ApiBtuMeter
from gwsproto.enums import PicoResetCause
from gwsproto.named_types import AsyncBtuParams, PicoHeartbeat
from scada_app import ScadaApp
from tests.actors.test_pico_identity import (
    CONFIG,
    LAYOUT_BOARD,
    PAIRS,
    Post,
    boot,
    btu_params,
    capture_sends,
    capture_threadsafe,
    with_real_pico,
)

CT_SETTINGS = {
    "CtFundamentalChannelName": "primary-pump-fundamental",
    "CtPlainChannelName": "primary-pump-plain",
    "CtDeviceType": "YhdcSct006",
    "MainsHz": 60,
    "CtRatio": 800,
    "CtPrimaryTurns": 1,
    "CtBurdenOhms": 470,
    "CtGainX1000": 1000,
    "AsyncCaptureDeltaCtMicroAmps": 20000,
}


def btu_actor(tmp_path: Path) -> ApiBtuMeter:
    pair = PAIRS["nolan"]
    app = boot(tmp_path, pair, with_real_pico(pair, "primary-btu", "HwUid"))
    actor = app.get_communicator_as_type("primary-btu", ApiBtuMeter)
    assert actor is not None
    return actor


FLOW_FIELDS = (
    "FlowChannelName",
    "SendHz",
    "FlowMeterType",
    "HzCalcMethod",
    "GpmFromHzMethod",
    "GallonsPerPulse",
    "AsyncCaptureDeltaGpmX100",
)


def btu_actor_with_a_ct(tmp_path: Path, read_flow: bool = True) -> ApiBtuMeter:
    """primary-btu as a real pico reading a CT: the component carries the
    CT settings, the layout the two current channels and the operational
    params their capture tuning. Without read_flow the pico reads the CT
    alone."""
    pair = PAIRS["nolan"]
    layout = with_real_pico(pair, "primary-btu", "HwUid")
    node = next(n for n in layout["ShNodes"] if n["Name"] == "primary-btu")
    component = next(c for c in layout["Components"] if c["ComponentId"] == node["ComponentId"])
    component.update(ReadCt=True, **CT_SETTINGS)
    if not read_flow:
        component["ReadFlow"] = False
        for key in FLOW_FIELDS:
            del component[key]
    flow = next(c for c in layout["DataChannels"] if c["Name"] == "primary-flow")
    for name in (CT_SETTINGS["CtFundamentalChannelName"], CT_SETTINGS["CtPlainChannelName"]):
        layout["DataChannels"].append(
            dict(
                flow,
                Name=name,
                DisplayName=name,
                TelemetryName="CurrentRmsMicroAmps",
                Quantity="Current",
                Id=str(uuid.uuid4()),
            )
        )
    ops = json.loads((CONFIG / pair[1]).read_text())
    tuning = next(t for t in ops["CaptureTuningList"] if t["ChannelName"] == "primary-flow")
    for name in (CT_SETTINGS["CtFundamentalChannelName"], CT_SETTINGS["CtPlainChannelName"]):
        ops["CaptureTuningList"].append(dict(tuning, ChannelName=name, AsyncCaptureDelta=20000))
    ops_path = tmp_path / pair[1]
    ops_path.write_text(json.dumps(ops))
    layout_path = tmp_path / pair[0]
    layout_path.write_text(json.dumps(layout))
    settings = ScadaApp.get_settings()
    settings.paths.hardware_layout = layout_path
    settings.paths.operational_params = ops_path
    settings.paths.mkdirs()
    app = ScadaApp(app_settings=settings)
    app.instantiate()
    actor = app.get_communicator_as_type("primary-btu", ApiBtuMeter)
    assert actor is not None
    return actor


def heartbeat(hw_uid: str) -> dict:
    return PicoHeartbeat(
        HwUid=hw_uid, UptimeS=42, ResetCause=PicoResetCause.SelfReset, RssiDbm=-74
    ).model_dump(mode="json")


def answer(actor: ApiBtuMeter, body: dict) -> dict:
    response = asyncio.run(actor._handle_async_btu_params_post(Post(body)))
    assert response.status == 200
    assert response.text
    return json.loads(response.text)


def test_a_heartbeat_from_the_layouts_pico_is_heard(tmp_path: Path) -> None:
    actor = btu_actor(tmp_path)
    queued = capture_threadsafe(actor)
    capture_sends(actor)
    actor.liveness.last_heard = 0.0

    response = asyncio.run(actor._handle_pico_heartbeat_post(Post(heartbeat("pico_1a2b3c"))))

    assert response.status == 200
    [message] = queued
    assert isinstance(message.Payload, PicoHeartbeat)
    actor.process_message(message)
    assert actor.liveness.last_heard > 0.0


def test_a_heartbeat_from_another_pico_is_not_heard(tmp_path: Path) -> None:
    actor = btu_actor(tmp_path)
    queued = capture_threadsafe(actor)
    actor.liveness.last_heard = 0.0

    asyncio.run(actor._handle_pico_heartbeat_post(Post(heartbeat("pico_ffffff"))))
    for message in queued:
        actor.process_message(message)

    assert actor.liveness.last_heard == 0.0


def test_a_heartbeat_that_does_not_decode_is_answered_200_and_not_heard(
    tmp_path: Path,
) -> None:
    actor = btu_actor(tmp_path)
    queued = capture_threadsafe(actor)
    body = dict(heartbeat("pico_1a2b3c"), Version="999")

    response = asyncio.run(actor._handle_pico_heartbeat_post(Post(body)))

    assert response.status == 200
    assert not [m for m in queued if isinstance(m.Payload, PicoHeartbeat)]


def test_a_params_answer_carries_the_flow_and_thermistors_and_no_ct(tmp_path: Path) -> None:
    actor = btu_actor(tmp_path)
    capture_threadsafe(actor)
    gt = actor._component.gt
    posted = btu_params(actor, LAYOUT_BOARD).model_dump(mode="json")
    posted["GallonsPerPulse"] = 0.5

    got = answer(actor, posted)

    assert got["Version"] == "120"
    assert got["ReadFlow"] is True
    assert got["FlowChannelName"] == gt.FlowChannelName
    assert got["GallonsPerPulse"] == gt.GallonsPerPulse != 0.5, "the layout's, not the pico's"
    assert got["ReadTemps"] is True
    assert (got["HotChannelName"], got["ColdChannelName"]) == (
        gt.HotChannelName,
        gt.ColdChannelName,
    )
    assert got["ReadCt"] is False
    assert not set(CT_SETTINGS) & set(got), "settings the component lacks are left out"
    assert "CaptureOffsetS" in got


def test_a_params_answer_turns_the_ct_on_with_the_layouts_settings(tmp_path: Path) -> None:
    actor = btu_actor_with_a_ct(tmp_path)
    capture_threadsafe(actor)

    got = answer(actor, btu_params(actor, LAYOUT_BOARD).model_dump(mode="json"))

    assert got["ReadCt"] is True
    assert {k: got[k] for k in CT_SETTINGS} == CT_SETTINGS
    assert {ch.Name for ch in actor.ct_channels} == {
        CT_SETTINGS["CtFundamentalChannelName"],
        CT_SETTINGS["CtPlainChannelName"],
    }
    assert {ch.Name for ch in actor.ct_channels} <= set(actor.channel_liveness)


def test_a_ct_only_pico_is_answered_without_flow(tmp_path: Path) -> None:
    """A pico reading its CT alone: no flow channel among the ones it
    reports, and an answer that turns flow off and names none of its
    settings."""
    actor = btu_actor_with_a_ct(tmp_path, read_flow=False)
    capture_threadsafe(actor)
    assert actor.flow_channel is None
    assert actor.channels == [actor.hot_temp_channel, actor.cold_temp_channel, *actor.ct_channels]

    got = answer(actor, btu_params(actor, LAYOUT_BOARD).model_dump(mode="json"))

    assert got["ReadFlow"] is False and got["ReadCt"] is True
    assert not {"FlowChannelName", "SendHz", "GallonsPerPulse", "AsyncCaptureDeltaGpmX100"} & set(got)
    assert got["CapturePeriodS"] == actor.capture_period_s


def test_the_fleet_firmwares_params_are_refused(tmp_path: Path) -> None:
    """A pico still on the fleet firmware posts 100: refused, it keeps its
    saved settings, and the refusal is reported."""
    actor = btu_actor(tmp_path)
    queued = capture_threadsafe(actor)
    body = btu_params(actor, LAYOUT_BOARD).model_dump(mode="json")
    body["Version"] = "100"

    response = asyncio.run(actor._handle_async_btu_params_post(Post(body)))

    assert response.status == 200 and not response.text
    assert [m for m in queued if not isinstance(m.Payload, PicoHeartbeat)]


def test_a_missing_heartbeat_is_logged_once_and_its_return_once(tmp_path: Path) -> None:
    actor = btu_actor(tmp_path)
    notes: list[str] = []
    actor.log = notes.append  # type: ignore[method-assign]
    queued = capture_threadsafe(actor)
    capture_sends(actor)

    asyncio.run(actor._handle_pico_heartbeat_post(Post(heartbeat("pico_1a2b3c"))))
    actor.process_message(queued.pop())
    actor.check_liveness()
    assert notes == []

    actor.heartbeat_watch.last_heard -= 30
    actor.check_liveness()
    actor.check_liveness()
    assert len(notes) == 1 and notes[0].startswith("heartbeat missing for 30 s")

    asyncio.run(actor._handle_pico_heartbeat_post(Post(heartbeat("pico_1a2b3c"))))
    actor.process_message(queued.pop())
    assert len(notes) == 2
    assert notes[1].startswith("heartbeat back after 30 s of silence: UptimeS 42, ResetCause SelfReset")


def test_a_heartbeat_from_the_layouts_pico_reaches_the_cycler(tmp_path: Path) -> None:
    actor = btu_actor(tmp_path)
    queued = capture_threadsafe(actor)
    sent = capture_sends(actor)

    asyncio.run(actor._handle_pico_heartbeat_post(Post(heartbeat("pico_1a2b3c"))))
    for message in queued:
        actor.process_message(message)

    assert [p for p in sent if isinstance(p, PicoHeartbeat)] == [
        PicoHeartbeat(**heartbeat("pico_1a2b3c"))
    ]


def test_a_heartbeat_from_another_pico_does_not_reach_the_cycler(tmp_path: Path) -> None:
    actor = btu_actor(tmp_path)
    queued = capture_threadsafe(actor)
    sent = capture_sends(actor)

    asyncio.run(actor._handle_pico_heartbeat_post(Post(heartbeat("pico_ffffff"))))
    for message in queued:
        actor.process_message(message)

    assert [p for p in sent if isinstance(p, PicoHeartbeat)] == []


def test_a_params_post_from_the_layouts_pico_reaches_the_cycler(tmp_path: Path) -> None:
    actor = btu_actor(tmp_path)
    queued = capture_threadsafe(actor)
    sent = capture_sends(actor)
    posted = btu_params(actor, LAYOUT_BOARD)

    asyncio.run(actor._handle_async_btu_params_post(Post(posted.model_dump(mode="json"))))
    for message in queued:
        actor.process_message(message)

    assert [p.HwUid for p in sent if isinstance(p, AsyncBtuParams)] == [posted.HwUid]
