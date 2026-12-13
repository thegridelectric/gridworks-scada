"""The muxed I²C op twins: every sema axiom refused by its counterexample."""

import pytest

from gwsproto.named_types import I2cReadBytes, I2cRegAddress, I2cWriteReg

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
