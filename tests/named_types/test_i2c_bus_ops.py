"""The muxed I²C op twins: every sema axiom refused by its counterexample."""

import pytest

from gwsproto.enums import I2cOperation
from gwsproto.named_types import I2cReadBurst, I2cReadBytes, I2cRegAddress, I2cResult, I2cWriteReg

TRIGGER = "6f74e8b9-4fc9-4b95-bd6f-2c150662b40e"


def write_reg(**overrides) -> dict:
    d = dict(
        Bus="scada",
        Address=I2cRegAddress(I2cAddress=96, RegisterIndex=0),
        NumBytes=2,
        Value=2048,
        TriggerId=TRIGGER,
    )
    d.update(overrides)
    return d


def test_i2c_write_reg_muxed_round_trips() -> None:
    op = I2cWriteReg(**write_reg(MuxName="DacMux", MuxChannel=2))
    assert I2cWriteReg.model_validate(op.model_dump(by_alias=True)) == op
    assert op.Version == "001"


def test_i2c_write_reg_axiom_1_rejects_num_bytes_out_of_range() -> None:
    with pytest.raises(ValueError, match="Axiom 1"):
        I2cWriteReg(**write_reg(NumBytes=3))


def test_i2c_write_reg_axiom_2_rejects_value_too_big_for_num_bytes() -> None:
    with pytest.raises(ValueError, match="Axiom 2"):
        I2cWriteReg(**write_reg(NumBytes=1, Value=256))


def test_i2c_write_reg_axiom_3_rejects_mux_name_without_channel() -> None:
    with pytest.raises(ValueError, match="Axiom 3"):
        I2cWriteReg(**write_reg(MuxName="DacMux"))


def test_i2c_read_bytes_axiom_1_rejects_mux_channel_without_name() -> None:
    with pytest.raises(ValueError, match="Axiom 1"):
        I2cReadBytes(Bus="scada", I2cAddress=96, NumBytes=24, MuxChannel=2, TriggerId=TRIGGER)


def read_burst(**overrides) -> dict:
    d = dict(
        Bus="scada",
        Address=I2cRegAddress(I2cAddress=72, RegisterIndex=0),
        NumBytes=2,
        Count=214,
        IntervalUs=1163,
        TriggerId=TRIGGER,
    )
    d.update(overrides)
    return d


def test_i2c_read_burst_muxed_round_trips() -> None:
    op = I2cReadBurst(**read_burst(MuxName="DacMux", MuxChannel=4))
    assert I2cReadBurst.model_validate(op.model_dump(by_alias=True)) == op


def test_i2c_read_burst_axiom_1_rejects_num_bytes_out_of_range() -> None:
    with pytest.raises(ValueError, match="Axiom 1"):
        I2cReadBurst(**read_burst(NumBytes=3))


def test_i2c_read_burst_axiom_2_rejects_mux_name_without_channel() -> None:
    with pytest.raises(ValueError, match="Axiom 2"):
        I2cReadBurst(**read_burst(MuxName="DacMux"))


def test_i2c_read_burst_axiom_3_rejects_a_burst_over_a_quarter_second() -> None:
    with pytest.raises(ValueError, match="Axiom 3"):
        I2cReadBurst(**read_burst(Count=215))


def burst_result(**overrides) -> dict:
    d = dict(
        Bus="scada",
        Operation=I2cOperation.ReadBurst,
        StartUnixMs=1700000000000,
        OffsetsUs=[0, 1170, 2331],
        Values=[32767, 32700, 32640],
        Success=True,
        CreatedMs=1700000000003,
        TriggerId=TRIGGER,
    )
    d.update(overrides)
    return d


def test_i2c_result_burst_round_trips() -> None:
    r = I2cResult(**burst_result())
    assert r.Version == "002"
    assert I2cResult.model_validate(r.model_dump(by_alias=True)) == r


def test_i2c_result_axiom_1_rejects_a_failure_without_an_error() -> None:
    with pytest.raises(ValueError, match="Axiom 1"):
        I2cResult(
            **burst_result(
                Success=False, StartUnixMs=None, OffsetsUs=None, Values=None
            )
        )


def test_i2c_result_axiom_2_a_rejects_burst_fields_on_a_register_read() -> None:
    with pytest.raises(ValueError, match="Axiom 2 .* clause a"):
        I2cResult(**burst_result(Operation=I2cOperation.ReadReg))


def test_i2c_result_axiom_2_a_rejects_a_successful_burst_without_its_samples() -> None:
    with pytest.raises(ValueError, match="Axiom 2 .* clause a"):
        I2cResult(**burst_result(Values=None))


def test_i2c_result_axiom_2_b_rejects_unequal_lists() -> None:
    with pytest.raises(ValueError, match="Axiom 2 .* clause b"):
        I2cResult(**burst_result(Values=[32767, 32700]))
