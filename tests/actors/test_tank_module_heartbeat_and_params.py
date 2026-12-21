"""The tank module actor's side of the pico's heartbeat and of
tank.module.params 210: a heartbeat from the layout's pico is heard, and a
params post is answered with the layout's capture settings and the pico's
own firmware commit and MAC address echoed back."""

import asyncio
from pathlib import Path

from actors.api_tank_module import ApiTankModule
from gwsproto.enums import PicoResetCause
from gwsproto.named_types import PicoHeartbeat, TankModuleParams
from tests.actors.test_pico_identity import (
    LAYOUT_BOARD,
    PAIRS,
    Post,
    boot,
    capture_sends,
    capture_threadsafe,
    tank_params,
    with_real_pico,
)


def tank_actor(tmp_path: Path) -> ApiTankModule:
    pair = PAIRS["nolan"]
    app = boot(tmp_path, pair, with_real_pico(pair, "tank1", "PicoHwUid"))
    actor = app.get_communicator_as_type("tank1", ApiTankModule)
    assert actor is not None
    return actor


def heartbeat(hw_uid: str) -> dict:
    return PicoHeartbeat(
        HwUid=hw_uid, UptimeS=42, ResetCause=PicoResetCause.SelfReset, RssiDbm=-74
    ).model_dump(mode="json")


def test_a_heartbeat_from_the_layouts_pico_is_heard(tmp_path: Path) -> None:
    actor = tank_actor(tmp_path)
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
    actor = tank_actor(tmp_path)
    queued = capture_threadsafe(actor)
    actor.liveness.last_heard = 0.0

    asyncio.run(actor._handle_pico_heartbeat_post(Post(heartbeat("pico_ffffff"))))
    for message in queued:
        actor.process_message(message)

    assert actor.liveness.last_heard == 0.0


def test_a_heartbeat_that_does_not_decode_is_answered_200_and_not_heard(
    tmp_path: Path,
) -> None:
    actor = tank_actor(tmp_path)
    queued = capture_threadsafe(actor)
    body = dict(heartbeat("pico_1a2b3c"), Version="999")

    response = asyncio.run(actor._handle_pico_heartbeat_post(Post(body)))

    assert response.status == 200
    assert not [m for m in queued if isinstance(m.Payload, PicoHeartbeat)]


def test_a_params_answer_echoes_the_picos_firmware_commit_and_mac(tmp_path: Path) -> None:
    actor = tank_actor(tmp_path)
    capture_threadsafe(actor)
    posted = tank_params(LAYOUT_BOARD)

    response = asyncio.run(actor._handle_params_post(Post(posted.model_dump(mode="json"))))

    assert response.status == 200 and response.text
    answered = TankModuleParams.model_validate_json(response.text)
    assert answered.Version == "210"
    assert answered.FirmwareCommit == posted.FirmwareCommit
    assert answered.MacAddress == posted.MacAddress
    assert answered.CapturePeriodS == actor.answered_params()["CapturePeriodS"]


def test_the_fleet_firmwares_params_are_refused(tmp_path: Path) -> None:
    """A pico still on the fleet firmware posts 200: refused, it keeps its
    saved settings, and the refusal is reported."""
    actor = tank_actor(tmp_path)
    queued = capture_threadsafe(actor)
    body = tank_params(LAYOUT_BOARD).model_dump(mode="json")
    del body["FirmwareCommit"]
    del body["MacAddress"]
    body["Version"] = "200"

    response = asyncio.run(actor._handle_params_post(Post(body)))

    assert response.status == 200 and not response.text
    assert [m for m in queued if not isinstance(m.Payload, TankModuleParams)]


def test_a_missing_heartbeat_is_logged_once_and_its_return_once(tmp_path: Path) -> None:
    actor = tank_actor(tmp_path)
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
    actor = tank_actor(tmp_path)
    queued = capture_threadsafe(actor)
    sent = capture_sends(actor)

    asyncio.run(actor._handle_pico_heartbeat_post(Post(heartbeat("pico_1a2b3c"))))
    for message in queued:
        actor.process_message(message)

    assert [p for p in sent if isinstance(p, PicoHeartbeat)] == [
        PicoHeartbeat(**heartbeat("pico_1a2b3c"))
    ]


def test_a_heartbeat_from_another_pico_does_not_reach_the_cycler(tmp_path: Path) -> None:
    actor = tank_actor(tmp_path)
    queued = capture_threadsafe(actor)
    sent = capture_sends(actor)

    asyncio.run(actor._handle_pico_heartbeat_post(Post(heartbeat("pico_ffffff"))))
    for message in queued:
        actor.process_message(message)

    assert [p for p in sent if isinstance(p, PicoHeartbeat)] == []


def test_a_params_post_from_the_layouts_pico_reaches_the_cycler(tmp_path: Path) -> None:
    actor = tank_actor(tmp_path)
    queued = capture_threadsafe(actor)
    sent = capture_sends(actor)
    posted = tank_params(LAYOUT_BOARD)

    asyncio.run(actor._handle_params_post(Post(posted.model_dump(mode="json"))))
    for message in queued:
        actor.process_message(message)

    assert [p for p in sent if isinstance(p, TankModuleParams)] == [posted]
