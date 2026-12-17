"""The pico BTU meter word decodes its own shape, pairs each of ReadFlow,
ReadTemps and ReadCt with the fields it needs, and reads at least one."""

from gwsproto.named_types import PicoBtuMeterComponentGt
from tests.named_types.sema_oracle import assert_conforms, assert_refused

FLOW_FIELDS = (
    "FlowChannelName",
    "SendHz",
    "FlowMeterType",
    "HzCalcMethod",
    "GpmFromHzMethod",
    "GallonsPerPulse",
    "AsyncCaptureDeltaGpmX100",
)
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
    "CtDeviceType",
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
        "FlowChannelName": "primary-flow",
        "HotChannelName": "hp-lwt",
        "ColdChannelName": "hp-ewt",
        "CtFundamentalChannelName": "primary-pump-fundamental",
        "CtPlainChannelName": "primary-pump-plain",
        "CtDeviceType": "YhdcSct006",
        "ReadFlow": True,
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
        "Version": "001",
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


def test_a_ct_only_meter_round_trips() -> None:
    d = component()
    d["ReadFlow"] = False
    d["ReadTemps"] = False
    for k in FLOW_FIELDS + TEMPERATURE_FIELDS:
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


def test_pico_btu_meter_component_gt_axiom_4_flow_read_without_a_flow_field() -> None:
    d = component()
    del d["GallonsPerPulse"]
    assert_refused(PicoBtuMeterComponentGt, d, match="Axiom 4")


def test_pico_btu_meter_component_gt_axiom_4_flow_fields_without_flow_read() -> None:
    d = component()
    d["ReadFlow"] = False
    assert_refused(PicoBtuMeterComponentGt, d, match="Axiom 4")


def test_pico_btu_meter_component_gt_axiom_5_no_sensor_group() -> None:
    d = component()
    d["ReadFlow"] = d["ReadTemps"] = d["ReadCt"] = False
    for k in FLOW_FIELDS + TEMPERATURE_FIELDS + CT_FIELDS:
        del d[k]
    assert_refused(PicoBtuMeterComponentGt, d, match="Axiom 5")
