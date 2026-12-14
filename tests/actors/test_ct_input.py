"""The CT reader's bus sequence: continuous config, one burst, mux closed."""

import asyncio
import math
import time
from types import SimpleNamespace

from gwsproto.enums import I2cOperation
from gwsproto.named_types import (
    I2cCtChannelConfig,
    I2cReadBurst,
    I2cResult,
    I2cWriteByte,
    I2cWriteReg,
)

from ct_inputs import Ads1115CtInput, CtAdc
from drivers import ads1115


def _codes() -> list[int]:
    volts_per_amp = 0.235
    peak = volts_per_amp * math.sqrt(2)
    lsb = ads1115.CT_FULL_SCALE_VOLTS / 32768
    return [
        int(round((1.65 + peak * math.sin(2 * math.pi * i / 72)) / lsb))
        for i in range(72)
    ]


class _Bus:
    def __init__(self, *, fail_burst: bool = False) -> None:
        self.fail_burst = fail_burst
        self.ops: list = []

    async def op(self, payload):
        self.ops.append(payload)
        created = int(time.time() * 1000)
        if isinstance(payload, I2cReadBurst):
            if self.fail_burst:
                return I2cResult(
                    Bus=payload.Bus,
                    Operation=I2cOperation.ReadBurst,
                    Success=False,
                    Error="nack",
                    CreatedMs=created,
                    TriggerId=payload.TriggerId,
                )
            codes = _codes()
            return I2cResult(
                Bus=payload.Bus,
                Operation=I2cOperation.ReadBurst,
                Success=True,
                StartUnixMs=created,
                OffsetsUs=[i * 1163 for i in range(len(codes))],
                Values=codes,
                CreatedMs=created,
                TriggerId=payload.TriggerId,
            )
        operation = (
            I2cOperation.WriteByte if isinstance(payload, I2cWriteByte) else I2cOperation.WriteReg
        )
        return I2cResult(
            Bus=payload.Bus,
            Operation=operation,
            Value=payload.Value,
            Success=True,
            CreatedMs=created,
            TriggerId=payload.TriggerId,
        )


def _input(bus: _Bus) -> Ads1115CtInput:
    device = Ads1115CtInput(
        CtAdc(
            bus_node=SimpleNamespace(name="i2c-bus"),
            capability=SimpleNamespace(
                I2cAddress=72, MuxName="DacMux", MuxChannel=4
            ),
            mux=SimpleNamespace(I2cAddress=112),
            data_rate_sps=860,
            channels=[
                I2cCtChannelConfig(
                    ChannelName="secondary-pump-current",
                    AdcChannel="P1",
                    VoltsPerAmp=0.235,
                )
            ],
        )
    )
    device.bus = bus
    return device


def test_a_burst_reports_microamps_and_closes_the_mux() -> None:
    bus = _Bus()
    read = asyncio.run(_input(bus).read("secondary-pump-current"))
    assert read.said == ()
    assert read.microamps is not None
    assert abs(read.microamps - 1_000_000) < 2000
    write, burst, close = bus.ops
    assert isinstance(write, I2cWriteReg)
    assert write.Value == ads1115.continuous_config_word("P1", 860)
    assert write.MuxName == "DacMux" and write.MuxChannel == 4
    assert isinstance(burst, I2cReadBurst)
    assert (burst.Count, burst.IntervalUs) == (72, 1163)
    assert burst.MuxName == "DacMux" and burst.MuxChannel == 4
    assert isinstance(close, I2cWriteByte)
    assert close.I2cAddress == 112 and close.Value == 0


def test_a_failed_burst_still_closes_the_mux() -> None:
    bus = _Bus(fail_burst=True)
    read = asyncio.run(_input(bus).read("secondary-pump-current"))
    assert read.microamps is None
    assert read.said[0].summary == "i2c-ct-burst"
    assert isinstance(bus.ops[-1], I2cWriteByte)
    assert bus.ops[-1].Value == 0
