"""One gw108 CT ADC: five mains cycles each poll, published as
mean-removed RMS current.

The actor's own loop is the trigger. Each enabled channel is read once
per its poll period. A reading is forwarded on the first sample, at each
capture-period boundary, and when it has moved by at least the channel's
async-capture delta from the last forwarded value. The forwarded readings
go out as one SyncedReadings to the primary scada. A channel that feeds a
derived also gets a SingleReading.
"""

import asyncio
import math
import time
from typing import Sequence

from gwproactor import MonitoredName
from gwproactor.message import PatInternalWatchdogMessage
from gwproto.message import Message
from result import Err, Ok, Result

from actors.sh_node_actor import ShNodeActor
from ct_inputs import ct_channels
from gwsproto.data_classes.components import I2cCtReaderComponent
from gwsproto.named_types import CaptureTuning, SingleReading, SyncedReadings
from gwsproto.property_format import SpaceheatName
from plant import CtInput, Heard, Streaks
from scada_app_interface import ScadaAppInterface


def report_due(
    now_s: float,
    value: int,
    last_reported_s: float | None,
    last_reported: int | None,
    period_s: int,
    delta: int | None,
) -> bool:
    """Whether this sample is forwarded. The first sample is, and so is
    the first sample in a new capture-period bucket. Between those, a
    sample is forwarded when a delta is set and the value has moved by
    at least that much from the last forwarded value."""
    if last_reported_s is None or last_reported is None:
        return True
    if int(now_s // period_s) > int(last_reported_s // period_s):
        return True
    return delta is not None and abs(value - last_reported) >= delta


class I2cCtReader(ShNodeActor):
    def __init__(self, name: str, services: ScadaAppInterface):
        super().__init__(name, services)
        component = self.node.component
        if not isinstance(component, I2cCtReaderComponent):
            raise ValueError(
                f"{self.name} expected I2cCtReaderComponent, got {type(component)}"
            )
        self.component = component
        self.channels = ct_channels(self.layout, self.node)
        self._stop_requested = False
        self.streaks = Streaks()
        self.adc = self.my_device(CtInput)
        self._last_reported: dict[SpaceheatName, int] = {}
        self._last_reported_s: dict[SpaceheatName, float] = {}

    def start(self) -> None:
        self.services.add_task(
            asyncio.create_task(self.main(), name=f"{self.name}-main")
        )
        self.log("I2cCtReader started")

    def stop(self) -> None:
        self._stop_requested = True

    async def join(self) -> None: ...

    def process_message(self, message: Message) -> Result[bool, BaseException]:
        if self.adc.hears(message.Payload) != Heard.NotMine:
            return Ok(True)
        return Err(
            ValueError(
                f"{self.name} received unexpected payload {type(message.Payload)}"
            )
        )

    @property
    def monitored_names(self) -> Sequence[MonitoredName]:
        return [MonitoredName(self.name, 120)]

    def _tuning(self, name: SpaceheatName) -> CaptureTuning:
        tuning = self.layout.capture_tuning_by_channel.get(name)
        if tuning is None:
            raise ValueError(f"{self.name}: {name} has no capture tuning")
        return tuning

    def _poll_s(self) -> float:
        """The shared read interval: the poll period when the tuning
        states one, otherwise the capture period, which is then also
        the interval a reading is forwarded on."""
        polls: dict[SpaceheatName, float] = {}
        for cfg in self.channels:
            tuning = self._tuning(cfg.ChannelName)
            if tuning.PollPeriodMs is None:
                polls[cfg.ChannelName] = float(tuning.CapturePeriodS)
            else:
                polls[cfg.ChannelName] = tuning.PollPeriodMs / 1000
        distinct = set(polls.values())
        if len(distinct) != 1:
            raise ValueError(
                f"{self.name}: poll periods differ across channels ({polls})"
            )
        return distinct.pop()

    def _select(
        self, readings: list[tuple[SpaceheatName, int]], now_s: float
    ) -> list[tuple[SpaceheatName, int]]:
        due: list[tuple[SpaceheatName, int]] = []
        for name, microamps in readings:
            tuning = self._tuning(name)
            if report_due(
                now_s,
                microamps,
                self._last_reported_s.get(name),
                self._last_reported.get(name),
                tuning.CapturePeriodS,
                tuning.AsyncCaptureDelta,
            ):
                due.append((name, microamps))
                self._last_reported[name] = microamps
                self._last_reported_s[name] = now_s
        return due

    async def main(self) -> None:
        if not self.component.gt.ConfigList:
            self.send_warning(summary="i2c-ct-reader-no-config", details="")
            return
        if not self.channels:
            return
        poll_s = self._poll_s()
        next_poll = (math.floor(time.time() / poll_s) + 1) * poll_s
        while not self._stop_requested:
            self._send(PatInternalWatchdogMessage(src=self.name))
            await asyncio.sleep(max(0.0, next_poll - time.time()))
            if self._stop_requested:
                return
            now = time.time()
            self._publish(self._select(await self._read_channels(), now))
            while next_poll <= now:
                next_poll += poll_s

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
