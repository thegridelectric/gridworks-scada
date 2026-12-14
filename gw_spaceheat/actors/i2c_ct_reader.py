"""One gw108 CT ADC: five mains cycles each capture period, published as
mean-removed RMS current.

The actor's own loop is the trigger. Each enabled channel is read once
per the reader's capture period, and the readings go out as one
SyncedReadings to the primary scada. A channel that feeds a derived
also gets a SingleReading.
"""

import asyncio
import time
from typing import Sequence

from gwproactor import MonitoredName
from gwproactor.message import PatInternalWatchdogMessage
from gwproto.message import Message
from result import Err, Ok, Result

from actors.sh_node_actor import ShNodeActor
from ct_inputs import ct_channels
from gwsproto.data_classes.components import I2cCtReaderComponent
from gwsproto.named_types import SingleReading, SyncedReadings
from gwsproto.property_format import SpaceheatName
from plant import CtInput, Heard, Streaks
from scada_app_interface import ScadaAppInterface


class I2cCtReader(ShNodeActor):
    def __init__(self, name: str, services: ScadaAppInterface):
        super().__init__(name, services)
        component = self.node.component
        if not isinstance(component, I2cCtReaderComponent):
            raise ValueError(f"{self.name} expected I2cCtReaderComponent, got {type(component)}")
        self.component = component
        self.channels = ct_channels(self.layout, self.node)
        self._stop_requested = False
        self.streaks = Streaks()
        self.adc = self.my_device(CtInput)

    def start(self) -> None:
        self.services.add_task(asyncio.create_task(self.main(), name=f"{self.name}-main"))
        self.log("I2cCtReader started")

    def stop(self) -> None:
        self._stop_requested = True

    async def join(self) -> None:
        ...

    def process_message(self, message: Message) -> Result[bool, BaseException]:
        if self.adc.hears(message.Payload) != Heard.NotMine:
            return Ok(True)
        return Err(ValueError(f"{self.name} received unexpected payload {type(message.Payload)}"))

    @property
    def monitored_names(self) -> Sequence[MonitoredName]:
        return [MonitoredName(self.name, 120)]

    def _period_s(self) -> int:
        periods: dict[SpaceheatName, int] = {}
        for cfg in self.channels:
            tuning = self.layout.capture_tuning_by_channel.get(cfg.ChannelName)
            if tuning is None:
                raise ValueError(f"{self.name}: {cfg.ChannelName} has no capture tuning")
            periods[cfg.ChannelName] = tuning.CapturePeriodS
        distinct = set(periods.values())
        if len(distinct) != 1:
            raise ValueError(f"{self.name}: capture periods differ across channels ({periods})")
        return distinct.pop()

    async def main(self) -> None:
        if not self.component.gt.ConfigList:
            self.send_warning(summary="i2c-ct-reader-no-config", details="")
            return
        if not self.channels:
            return
        period = self._period_s()
        next_capture = ((int(time.time()) // period) + 1) * period
        while not self._stop_requested:
            self._send(PatInternalWatchdogMessage(src=self.name))
            await asyncio.sleep(max(0.0, next_capture - time.time()))
            if self._stop_requested:
                return
            self._publish(await self._read_channels())
            now = time.time()
            while next_capture <= now:
                next_capture += period

    async def _read_channels(self) -> list[tuple[SpaceheatName, int]]:
        readings: list[tuple[SpaceheatName, int]] = []
        for cfg in self.channels:
            read = await self.adc.read(cfg.ChannelName)
            for said in self.streaks.fresh(cfg.ChannelName, read.said):
                self.send_warning(
                    summary=said.summary,
                    details=f"{cfg.ChannelName}: {said.details}",
                )
            if read.microamps is not None:
                readings.append((cfg.ChannelName, read.microamps))
        return readings

    def _publish(self, readings: list[tuple[SpaceheatName, int]]) -> None:
        if not readings:
            return
        now_ms = int(time.time() * 1000)
        for name, microamps in readings:
            if self.layout.feeds_derived([name]):
                self._send_to(
                    self.derived_generator,
                    SingleReading(
                        ChannelName=name,
                        Value=microamps,
                        ScadaReadTimeUnixMs=now_ms,
                    ),
                )
        self._send_to(
            self.primary_scada,
            SyncedReadings(
                ChannelNameList=[name for name, _ in readings],
                ValueList=[microamps for _, microamps in readings],
                ScadaReadTimeUnixMs=now_ms,
            ),
        )
