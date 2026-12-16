"""The pico BTU meter word decodes its own shape and pairs ReadTemps and
ReadCt with the fields each needs."""

from gwsproto.named_types import PicoBtuMeterComponentGt
from tests.named_types.sema_oracle import assert_conforms, assert_refused

TEMPERATURE_FIELDS = (
    "HotChannelName",
    "ColdChannelName",
    "TempCalcMethod",
    "ThermistorBeta",
    "AsyncCaptureDeltaCelsiusX100",
)
CT_FIELDS = (
    "CtFundamentalChannelName",
    "CtPlainChannelName",
    "MainsHz",
    "CtRatio",
    "CtPrimaryTurns",
    "CtBurdenOhms",
    "CtGainX1000",
    "AsyncCaptureDeltaCtMicroAmps",
)


def component() -> dict:
    return {
        "ComponentId": "7fc24a16-37e6-442b-83cb-9b5be5a3cce9",
        "DeviceType": "Gw101",
        "SerialNumber": "example",
        "FlowChannelName": "scada",
        "HotChannelName": "hp-lwt",
        "ColdChannelName": "hp-ewt",
        "CtFundamentalChannelName": "primary-pump-fundamental",
        "CtPlainChannelName": "primary-pump-plain",
        "ReadTemps": True,
        "ReadCt": True,
        "MainsHz": 60,
        "CtRatio": 800,
        "CtPrimaryTurns": 1,
        "CtBurdenOhms": 470,
        "CtGainX1000": 1000,
        "SendHz": False,
        "FlowMeterType": "MakeModel",
        "HzCalcMethod": "BasicExpWeightedAvg",
        "TempCalcMethod": "SimpleBeta",
        "GpmFromHzMethod": "Constant",
        "ThermistorBeta": 3977,
        "GallonsPerPulse": 1,
        "AsyncCaptureDeltaGpmX100": 0,
        "AsyncCaptureDeltaCelsiusX100": 20,
        "AsyncCaptureDeltaCtMicroAmps": 20000,
        "PicoBoardVariant": "PicoRaspberryWifi2040",
        "TypeName": "pico.btu.meter.component.gt",
        "Version": "000",
    }


def test_pico_btu_meter_component_gt_round_trip() -> None:
    d = component()
    word = PicoBtuMeterComponentGt.model_validate(d)
    assert word.model_dump(by_alias=True, exclude_none=True) == d
    assert_conforms(word)


def test_a_flow_only_meter_without_a_ct_round_trips() -> None:
    d = component()
    d["ReadTemps"] = False
    d["ReadCt"] = False
    for k in TEMPERATURE_FIELDS + CT_FIELDS:
        del d[k]
    word = PicoBtuMeterComponentGt.model_validate(d)
    assert word.model_dump(by_alias=True, exclude_none=True) == d
    assert_conforms(word)


def test_pico_btu_meter_component_gt_axiom_1_ct_read_without_a_ct_field() -> None:
    d = component()
    del d["CtBurdenOhms"]
    assert_refused(PicoBtuMeterComponentGt, d, match="Axiom 1")


def test_pico_btu_meter_component_gt_axiom_1_ct_fields_without_ct_read() -> None:
    d = component()
    d["ReadCt"] = False
    assert_refused(PicoBtuMeterComponentGt, d, match="Axiom 1")


def test_pico_btu_meter_component_gt_axiom_2_mains_hz_other_than_50_or_60() -> None:
    d = component()
    d["MainsHz"] = 400
    assert_refused(PicoBtuMeterComponentGt, d, match="Axiom 2")


def test_pico_btu_meter_component_gt_axiom_3_temps_read_without_a_temperature_field() -> None:
    d = component()
    del d["ThermistorBeta"]
    assert_refused(PicoBtuMeterComponentGt, d, match="Axiom 3")


def test_pico_btu_meter_component_gt_axiom_3_temperature_fields_without_temps_read() -> None:
    d = component()
    d["ReadTemps"] = False
    assert_refused(PicoBtuMeterComponentGt, d, match="Axiom 3")
