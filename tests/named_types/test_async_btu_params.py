"""Tests async.btu.params type, version 120"""

import pytest
from tests.named_types.sema_oracle import assert_conforms, assert_refused

from gwsproto.enums import PicoBoardVariant
from gwsproto.named_types import AsyncBtuParams

WIRE_120 = {
    "HwUid": "pico_3a202a",
    "ActorNodeName": "primary-btu",
    "ReadFlow": True,
    "FlowChannelName": "primary-flow",
    "SendHz": False,
    "ReadCt": True,
    "ReadTemps": True,
    "HotChannelName": "hp-lwt",
    "ColdChannelName": "hp-ewt",
    "CtFundamentalChannelName": "primary-pump-fundamental",
    "CtDeviceType": "YhdcSct006",
    "CtPlainChannelName": "primary-pump-plain",
    "MainsHz": 60,
    "CtRatio": 800,
    "CtPrimaryTurns": 1,
    "CtBurdenOhms": 470,
    "CtGainX1000": 1000,
    "ThermistorBeta": 3977,
    "CapturePeriodS": 60,
    "GallonsPerPulse": 0.0009,
    "AsyncCaptureDeltaGpmX100": 10,
    "AsyncCaptureDeltaCelsiusX100": 20,
    "AsyncCaptureDeltaCtMicroAmps": 20000,
    "PicoBoardVariant": "PicoRaspberryWifi2040",
    "MicropythonVersion": "1.29.0",
    "FirmwareCommit": "9f4c1d2e7a8b0c3d5e6f70819a2b3c4d5e6f7081",
    "MacAddress": "28:cd:c1:0f:3a:20",
    "TypeName": "async.btu.params",
    "Version": "120",
}


def test_round_trip() -> None:
    word = AsyncBtuParams.model_validate(WIRE_120)
    assert word.model_dump(by_alias=True, exclude_none=True) == WIRE_120
    assert_conforms(word)


def test_unknown_board_coerces_to_unknown() -> None:
    d = dict(WIRE_120, PicoBoardVariant="Esp32Something")
    assert AsyncBtuParams.model_validate(d).PicoBoardVariant == PicoBoardVariant.Unknown


def test_the_fleet_firmwares_100_is_rejected() -> None:
    """The scada speaks 120 only: a pico still on the fleet firmware's 100
    is refused, and keeps running on its saved settings."""
    d = {
        k: v
        for k, v in WIRE_120.items()
        if k not in ("ReadFlow", "ReadCt", "ReadTemps", "FirmwareCommit", "MacAddress")
        and not k.startswith("Ct")
        and k not in ("MainsHz", "AsyncCaptureDeltaCtMicroAmps")
    }
    d.update(ReadCtVoltage=False, Version="100")
    with pytest.raises(ValueError):
        AsyncBtuParams.model_validate(d)


def test_async_btu_params_axiom_1_read_ct_without_a_ct_field() -> None:
    d = {k: v for k, v in WIRE_120.items() if k != "CtBurdenOhms"}
    assert_refused(AsyncBtuParams, d, "Axiom 1")


def test_async_btu_params_axiom_2_mains_hz_other_than_50_or_60() -> None:
    assert_refused(AsyncBtuParams, dict(WIRE_120, MainsHz=55), "Axiom 2")


def test_async_btu_params_axiom_3_read_temps_false_with_temperature_fields() -> None:
    assert_refused(AsyncBtuParams, dict(WIRE_120, ReadTemps=False), "Axiom 3")


def test_async_btu_params_axiom_4_read_flow_false_with_flow_fields() -> None:
    assert_refused(AsyncBtuParams, dict(WIRE_120, ReadFlow=False), "Axiom 4")
