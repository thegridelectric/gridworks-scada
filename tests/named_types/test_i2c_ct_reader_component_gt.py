"""Tests i2c.ct.reader.component.gt type, version 000"""

from gwsproto.named_types import I2cCtReaderComponentGt
from tests.named_types.sema_oracle import assert_refused


def base_component() -> dict:
    return {
        "ComponentId": "3f1c0a7e-6b24-4d8a-9c55-1e7a2b4d6f80",
        "BoardComponentId": "9b1c5e2a-77d4-4f6e-8c3a-5f2e9d101b44",
        "ConfigList": [
            {
                "ChannelName": "secondary-pump-current",
                "AdcChannel": "P1",
                "VoltsPerAmp": 0.235,
                "TypeName": "i2c.ct.channel.config",
                "Version": "000",
            }
        ],
        "AdcName": "Ct",
        "DataRateSps": 860,
        "TypeName": "i2c.ct.reader.component.gt",
        "Version": "000",
    }


def test_i2c_ct_reader_component_gt_generated() -> None:
    d = base_component()
    assert I2cCtReaderComponentGt.model_validate(d).model_dump(exclude_none=True) == d


def test_i2c_ct_reader_component_gt_axiom_1_duplicate_channel() -> None:
    d = base_component()
    d["ConfigList"].append(dict(d["ConfigList"][0]))
    assert_refused(
        I2cCtReaderComponentGt,
        d,
        match="Axiom 1 \\(ChannelNameUniqueness\\) failed",
    )
