"""The BTU meter actor's side of the pico's heartbeat and of async.btu.params
120: a heartbeat from the layout's pico is heard, and a params post is
answered with the layout's thermistor and CT settings, leaving out every
setting the component does not have."""

import asyncio
import json
import uuid
from pathlib import Path

from actors.api_btu_meter import ApiBtuMeter
from gwsproto.enums import PicoResetCause
from gwsproto.named_types import PicoHeartbeat
from scada_app import ScadaApp
from tests.actors.test_pico_identity import (
    CONFIG,
    LAYOUT_BOARD,
    PAIRS,
    Post,
    boot,
    btu_params,
    capture_threadsafe,
    with_real_pico,
)

CT_SETTINGS = {
    "CtFundamentalChannelName": "primary-pump-fundamental",
    "CtPlainChannelName": "primary-pump-plain",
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


def btu_actor_with_a_ct(tmp_path: Path) -> ApiBtuMeter:
    """primary-btu as a real pico reading a CT: the component carries the
    CT settings, the layout the two current channels and the operational
    params their capture tuning."""
    pair = PAIRS["nolan"]
    layout = with_real_pico(pair, "primary-btu", "HwUid")
    node = next(n for n in layout["ShNodes"] if n["Name"] == "primary-btu")
    component = next(c for c in layout["Components"] if c["ComponentId"] == node["ComponentId"])
    component.update(ReadCt=True, **CT_SETTINGS)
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


def test_a_params_answer_carries_the_thermistors_and_no_ct(tmp_path: Path) -> None:
    actor = btu_actor(tmp_path)
    capture_threadsafe(actor)
    gt = actor._component.gt

    got = answer(actor, btu_params(actor, LAYOUT_BOARD).model_dump(mode="json"))

    assert got["Version"] == "120"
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
