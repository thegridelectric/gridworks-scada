"""Tests tank.module.params type, version 210"""

import pytest
from tests.named_types.sema_oracle import assert_refused

from gwsproto.enums import PicoBoardVariant
from gwsproto.named_types import TankModuleParams

WIRE_210 = {
    "HwUid": "pico_1a2b3c",
    "ActorNodeName": "tank1",
    "PicoAB": "a",
    "CapturePeriodS": 60,
    "Samples": 1000,
    "NumSampleAverages": 10,
    "AsyncCaptureDeltaMicroVolts": 2000,
    "PicoBoardVariant": "PicoRaspberryWifi2040",
    "MicropythonVersion": "1.24.1",
    "FirmwareCommit": "9f4c1d2e7a8b0c3d5e6f70819a2b3c4d5e6f7081",
    "MacAddress": "28:cd:c1:0f:1a:2b",
    "TypeName": "tank.module.params",
    "Version": "210",
}


def test_tank_module_params_generated() -> None:
    d2 = TankModuleParams.model_validate(WIRE_210).model_dump(exclude_none=True)

    assert d2 == WIRE_210


def test_tank_module_params_axiom_1() -> None:
    d = dict(WIRE_210, PicoAB="c")
    assert_refused(TankModuleParams, d, "Axiom 1")


def test_unknown_board_coerces_to_unknown() -> None:
    d = dict(WIRE_210, PicoBoardVariant="Esp32Something")
    assert (
        TankModuleParams.model_validate(d).PicoBoardVariant == PicoBoardVariant.Unknown
    )


def test_version_200_wire_shape_is_rejected() -> None:
    """The scada accepts 210 only; a pico still on the fleet's 200 firmware
    is rejected."""
    d = {k: v for k, v in WIRE_210.items() if k not in ("FirmwareCommit", "MacAddress")}
    d["Version"] = "200"
    with pytest.raises(ValueError):  # twin-only: the scada decodes one version
        TankModuleParams.model_validate(d)


def test_a_malformed_mac_address_is_rejected() -> None:
    with pytest.raises(ValueError):
        TankModuleParams.model_validate(dict(WIRE_210, MacAddress="28cdc10f1a2b"))
