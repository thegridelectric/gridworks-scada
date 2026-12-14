"""One CT ADC as its reader asks for a channel.

A read writes the continuous config, waits one conversion, burst-reads
five cycles, then writes 0 to the mux so that address is not left
selected. The samples become mean-removed RMS microamps.
"""

import asyncio
import uuid
from typing import NamedTuple

from gwsproto.data_classes.components import I2cCtReaderComponent
from gwsproto.data_classes.hydronic_layout import HydronicLayout
from gwsproto.data_classes.sh_node import ShNode
from gwsproto.enums import TelemetryName
from gwsproto.named_types import (
    I2cCtChannelConfig,
    I2cCtInterfaceCapability,
    I2cMux,
    I2cReadBurst,
    I2cRegAddress,
    I2cWriteByte,
    I2cWriteReg,
)
from gwsproto.property_format import SpaceheatName

from bus_talk import BusTalk, the_bus_node
from ct_reading import burst_shape, mean_removed_rms_microamps
from drivers import ads1115
from plant import CtInput, CtRead, Heard, Said


class CtAdc(NamedTuple):
    """Where a reader's channels sit on its board. Interior to the scada
    and never serialised."""

    bus_node: ShNode
    capability: I2cCtInterfaceCapability
    mux: I2cMux | None
    data_rate_sps: int
    channels: list[I2cCtChannelConfig]


def ct_channels(layout: HydronicLayout, node: ShNode) -> list[I2cCtChannelConfig]:
    """The reader's enabled channels. A disabled reader or channel is absent."""
    component = node.component
    assert isinstance(component, I2cCtReaderComponent)
    if layout.node_disabled(node.name):
        return []
    enabled: list[I2cCtChannelConfig] = []
    for cfg in component.gt.ConfigList:
        if cfg.ChannelName not in layout.data_channels:
            raise ValueError(f"{node.name}: channel {cfg.ChannelName} not found in layout")
        ch = layout.data_channels[cfg.ChannelName]
        if layout.channel_disabled(ch.Name):
            continue
        if ch.TelemetryName != TelemetryName.CurrentRmsMicroAmps:
            raise ValueError(
                f"{node.name}: {ch.Name} is {ch.TelemetryName}, "
                "and a CT channel reports CurrentRmsMicroAmps"
            )
        enabled.append(cfg)
    return enabled


def resolve_ct_adc(layout: HydronicLayout, node: ShNode) -> CtAdc:
    """AdcName resolved against the component's own board record. The
    layout's BoardResolution axiom guarantees the name is the record's CtAdc."""
    component = node.component
    assert isinstance(component, I2cCtReaderComponent)
    record = component.board_component.device_type
    capability = record.CtAdc
    if capability is None or capability.Name != component.gt.AdcName:
        raise ValueError(
            f"{node.name}: AdcName {component.gt.AdcName!r} is not the board record's CtAdc"
        )
    try:
        ads1115.continuous_config_word("P0", component.gt.DataRateSps)
    except KeyError:
        raise ValueError(
            f"{node.name}: DataRateSps {component.gt.DataRateSps} is not an ADS1115 rate"
        ) from None
    mux = None
    if capability.MuxName is not None:
        mux = next((m for m in record.Muxes if m.MuxName == capability.MuxName), None)
        if mux is None:
            raise ValueError(
                f"{node.name}: mux {capability.MuxName!r} is not on the board record"
            )
    return CtAdc(
        bus_node=the_bus_node(layout, node.name),
        capability=capability,
        mux=mux,
        data_rate_sps=component.gt.DataRateSps,
        channels=ct_channels(layout, node),
    )


def failed(summary: str, details: str) -> CtRead:
    return CtRead(None, (Said(summary, details, True),))


class Ads1115CtInput(CtInput):
    def __init__(self, at: CtAdc) -> None:
        self.at = at
        self.bus = BusTalk(at.bus_node)

    def attach(self, send) -> None:
        self.bus.attach(send)

    def hears(self, payload) -> Heard:
        return Heard.Taken if self.bus.hears(payload) else Heard.NotMine

    async def read(self, channel_name: SpaceheatName) -> CtRead:
        cfg = next((c for c in self.at.channels if c.ChannelName == channel_name), None)
        if cfg is None:
            return failed("i2c-ct-unknown-channel", f"{channel_name} is not on this reader")
        try:
            read = await self._convert(cfg)
        except Exception as e:  # noqa: BLE001
            read = failed("i2c-ct-read-failed", str(e))
        return await self._finish(read)

    async def _convert(self, cfg: I2cCtChannelConfig) -> CtRead:
        bus_name = self.at.bus_node.name
        address = self.at.capability.I2cAddress
        count, interval_us = burst_shape(self.at.data_rate_sps)
        word = ads1115.continuous_config_word(str(cfg.AdcChannel), self.at.data_rate_sps)
        start = await self.bus.op(
            I2cWriteReg(
                Bus=bus_name,
                Address=I2cRegAddress(I2cAddress=address, RegisterIndex=ads1115.CONFIG_REG),
                NumBytes=2,
                Value=word,
                MuxName=self.at.capability.MuxName,
                MuxChannel=self.at.capability.MuxChannel,
                TriggerId=str(uuid.uuid4()),
            )
        )
        if start is None:
            return failed("i2c-ct-bus-timeout", "bus op timeout starting the burst")
        if not start.Success:
            return failed("i2c-ct-config", start.Error or "config write failed")
        await asyncio.sleep(ads1115.conversion_wait_s(self.at.data_rate_sps))
        burst = await self.bus.op(
            I2cReadBurst(
                Bus=bus_name,
                Address=I2cRegAddress(I2cAddress=address, RegisterIndex=ads1115.CONVERSION_REG),
                NumBytes=2,
                Count=count,
                IntervalUs=interval_us,
                MuxName=self.at.capability.MuxName,
                MuxChannel=self.at.capability.MuxChannel,
                TriggerId=str(uuid.uuid4()),
            )
        )
        if burst is None:
            return failed("i2c-ct-bus-timeout", "bus op timeout reading the burst")
        if not burst.Success or not burst.Values:
            return failed("i2c-ct-burst", burst.Error or "burst returned no samples")
        if len(burst.Values) != count:
            return failed(
                "i2c-ct-short-burst",
                f"{len(burst.Values)} samples, expected {count}",
            )
        microamps = mean_removed_rms_microamps(list(burst.Values), cfg.VoltsPerAmp)
        return CtRead(microamps, ())

    async def _finish(self, read: CtRead) -> CtRead:
        error = await self._close_mux()
        if error is None:
            return read
        return CtRead(read.microamps, read.said + (Said("i2c-ct-mux-open", error, True),))

    async def _close_mux(self) -> str | None:
        if self.at.mux is None:
            return None
        try:
            result = await self.bus.op(
                I2cWriteByte(
                    Bus=self.at.bus_node.name,
                    I2cAddress=self.at.mux.I2cAddress,
                    Value=0,
                    TriggerId=str(uuid.uuid4()),
                )
            )
        except Exception as e:  # noqa: BLE001
            return str(e)
        if result is None:
            return "bus op timeout closing the mux"
        if not result.Success:
            return result.Error or "mux close failed"
        return None


class SilentCtInput(CtInput):
    """A simulated board's CT reader: nothing to sample, and nothing to say."""

    async def read(self, channel_name: SpaceheatName) -> CtRead:
        return CtRead(None, ())
