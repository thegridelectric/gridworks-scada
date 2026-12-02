"""Container for data Scada uses in building status and snapshot messages, separated from Scada for clarity,
not necessarily re-use. """

import json
import os
import asyncio
import time
import uuid
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Union

from actors.config import ScadaPathsSettings, ScadaSettings
from gwsproto.data_classes.data_channel import DataChannel
from gwsproto.data_classes.derived_channel import DerivedChannel
from gwsproto.data_classes.hydronic_layout import HydronicLayout
from gwsproto.named_types import (
    ChannelReadings,
    RecordedSetpoints,
    Report,
    SingleReading,
    SingleMachineState,
)

from gwsproto.named_types import (
    Ha1Params,
    HeatingForecast,
    SnapshotSpaceheat,
)
from gwsproto.property_format import LeftRightDotStr, SpaceheatName


from actors.config import DEFAULT_OPS_PARAMS_FILE
from actors.hydronic.store_temps import scrub_and_fill_store_temps, store_layer_names, temperature_channel_names
from gwsproto.names.hydronic_spaceheat.channel_names import HydronicSpaceheatChannelNames as HCN
from sema_to_dc import OperationalParams, decode_operational_params


def load_operational_params(settings: ScadaPathsSettings) -> OperationalParams:
    """Load the home's authored operational-params artifact, decoded through
    its own family's word. The artifact is REQUIRED — its values have no
    defaults anywhere else. Pairing with the layout family is enforced at
    layout load (sema_to_dc.check_approved_pair)."""
    path = Path(settings.paths.operational_params)
    if not path.exists():
        raise FileNotFoundError(
            f"Operational params artifact not found at {path}. Every home needs "
            f"its authored {DEFAULT_OPS_PARAMS_FILE} (set paths.operational_params, "
            "or place it beside the hardware layout in the same folder)."
        )
    return decode_operational_params(json.loads(path.read_text()))


RECORDED_SETPOINTS_FILE = "recorded-setpoints.json"


def write_text_atomically(path: Path, text: str) -> None:
    """Replace the file in one step, so neither a reader nor a power cut
    meets a half-written one."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def save_operational_params(settings: ScadaSettings, ops: OperationalParams) -> None:
    """Write the params the scada now runs over its operational-params
    file."""
    write_text_atomically(
        Path(settings.paths.operational_params),
        json.dumps(ops.model_dump(by_alias=True, exclude_none=True, mode="json"), indent=2) + "\n",
    )


def load_recorded_setpoints(
    settings: ScadaSettings, scada_alias: LeftRightDotStr
) -> dict[SpaceheatName, SingleReading]:
    """The recorded setpoints this scada last wrote, by channel name; none
    when it has written none, or when the file is another scada's."""
    path = Path(settings.paths.data_dir) / RECORDED_SETPOINTS_FILE
    if not path.exists():
        return {}
    record = RecordedSetpoints.model_validate_json(path.read_text())
    if record.ScadaAlias != scada_alias:
        return {}
    return {reading.ChannelName: reading for reading in record.SetpointList}


def save_recorded_setpoints(
    settings: ScadaSettings, scada_alias: LeftRightDotStr, setpoints: dict[SpaceheatName, SingleReading]
) -> None:
    record = RecordedSetpoints(ScadaAlias=scada_alias, SetpointList=list(setpoints.values()))
    write_text_atomically(
        Path(settings.paths.data_dir) / RECORDED_SETPOINTS_FILE,
        json.dumps(record.model_dump(by_alias=True, exclude_none=True, mode="json"), indent=2) + "\n",
    )


class UnknownChannels(NamedTuple):
    """The data channels the scada holds no usable value for."""

    no_value: list[str]
    """Names of channels with no latest value: never read, or flushed."""
    stale: list[str]
    """Names of channels whose latest value is older than the flatline bound."""


class ScadaData:

    def __init__(
        self,
        settings: ScadaSettings,
        hardware_layout: HydronicLayout,
        ops: OperationalParams,
    ):
        self.reports_to_store: Dict[str, Report] = {}
        self.seconds_by_channel: Dict[str, int] = {}

        self.settings: ScadaSettings = settings
        self.layout: HydronicLayout = hardware_layout
        # The authored operational params — the runtime source for the control/
        # optimization values (OPS-408's live-update transport is the eventual
        # writer).
        self.ops: OperationalParams = ops
        self.ha1_params: Ha1Params = self.make_ha1_params(ops)
        # The last reading each learned zone setpoint channel carried, kept
        # across restarts (actors/hydronic/cold.py).
        self.recorded_setpoints: dict[SpaceheatName, SingleReading] = load_recorded_setpoints(
            settings, hardware_layout.scada_g_node_alias
        )
        self.my_data_channels = self.get_my_data_channels()
        self.my_derived_channels = self.get_my_derived_channels()
        self.my_channels: list[Union[DataChannel, DerivedChannel]] = self.my_data_channels + self.my_derived_channels
        self.recent_machine_states = {}
        self.latest_machine_state: dict[str, SingleMachineState] = {} # latest state by node name
        self.latest_channel_values: Dict[str, int | None] = {
            ch.Name: None for ch in self.my_channels
        }
        self.latest_channel_unix_ms: Dict[str, int | None] = {
            ch.Name: None for ch in self.my_channels
        }
        # The value a flush cleared from latest_channel_values, by channel
        # name; read through last_real_value.
        self.last_real_channel_values: Dict[str, int] = {}
        self.latest_temperatures_f: Dict[str, float] = {}
        self._temperature_channels = set(temperature_channel_names(hardware_layout))
        self._store_layers = store_layer_names(hardware_layout.store_tanks)
        self._store_layer_set = set(self._store_layers)
        # Two one-shot readiness facts the leaf ally awaits before its first
        # judgment: the derived generator sets first_forecast when it stores
        # its first heating forecast; the scada sets buffer_fresh_once the
        # first time the family's dispatch channels are all fresh.
        self.first_forecast = asyncio.Event()
        self.buffer_fresh_once = asyncio.Event()

        self.recent_channel_values: Dict[str, List] = {
            ch.Name: [] for ch in self.my_channels
        }
        self.recent_channel_unix_ms: Dict[str, List] = {
            ch.Name: [] for ch in self.my_channels
        }
        self.latest_power_w: Optional[int] = None
        self.heating_forecast: HeatingForecast | None = None
        self.recent_fsm_reports = {}
        self.flush_recent_readings()

    def make_ha1_params(self, ops: OperationalParams) -> Ha1Params:
        return Ha1Params(
            AlphaTimes10=ops.HeatingCurve.BaselineAlphaTimes10,
            BetaTimes100=ops.HeatingCurve.BaselineBetaTimes100,
            GammaEx6=ops.HeatingCurve.BaselineGammaEx6,
            IntermediatePowerKw=ops.HeatingCurve.IntermediatePowerKw,
            IntermediateRswtF=ops.HeatingCurve.IntermediateRswtF,
            DdPowerKw=ops.HeatingCurve.DdPowerKw,
            DdRswtF=ops.HeatingCurve.DdRswtF,
            DdDeltaTF=ops.HeatingCurve.DdDeltaTF,
            HpMaxKwEl=ops.HpMaxKwEl,
            MaxEwtF=ops.HeatingCurve.MaxEwtF,
            LoadOverestimationPercent=ops.LoadOverestimationPercent,
            CopIntercept=ops.CopCurve.Intercept,
            CopLwtMinusOatCoeff=ops.CopCurve.LwtMinusOatCoeff,
            HpTurnOnMinutes=ops.HpTurnOnMinutes,
        )

    def get_my_data_channels(self) -> List[DataChannel]:
        return list(self.layout.data_channels.values())
    
    def get_my_derived_channels(self) -> List[DerivedChannel]:
        return list(self.layout.derived_channels.values())

    def channel_has_value(self, channel: str) -> bool:
        return (
            channel in self.latest_channel_values
            and self.latest_channel_values[channel] is not None
        )

    def flush_channel_from_latest(self, channel_name: str) -> None:
        """
        A data channel has flatlined; set its dict value to None
        """
        if channel_name in self.latest_channel_values and self.latest_channel_values[channel_name] is not None:
            print(f"Channel {channel_name} flatlined - removing from snapshots!")
            self.last_real_channel_values[channel_name] = self.latest_channel_values[channel_name]
        self.latest_channel_values[channel_name] = None
        self.latest_channel_unix_ms[channel_name] = None
        self.note_temperature_reading(channel_name)

    def note_temperature_reading(self, channel_name: str) -> list[str]:
        """Set or drop this one key in latest_temperatures_f.

        A value converts and replaces that key. None, or a value that does
        not convert, drops it. A store layer then re-runs the store scrub
        on the shared dict, filling a missing layer from the one below.
        Any other channel is ignored. Returns a note when conversion fails."""
        if channel_name not in self._temperature_channels:
            return []
        notes: list[str] = []
        raw = self.latest_channel_values.get(channel_name)
        if raw is None:
            self.latest_temperatures_f.pop(channel_name, None)
        else:
            try:
                temperature = self.layout.channel_registry.temperature(channel_name, raw)
            except Exception as e:
                notes.append(f"Temperature conversion failed for {channel_name}: {e}")
                self.latest_temperatures_f.pop(channel_name, None)
            else:
                self.latest_temperatures_f[channel_name] = round(temperature.f, 1)
        if channel_name in self._store_layer_set:
            self._rescrub_store()
        return notes

    def _rescrub_store(self) -> None:
        """Rebuild the store layers from the readings that are still live,
        then fill the gaps. Previously filled layers are not readings."""
        kept = {
            name: value
            for name, value in self.latest_temperatures_f.items()
            if name not in self._store_layer_set
        }
        for layer in self._store_layers:
            if self.latest_channel_values.get(layer) is None:
                continue
            value = self.latest_temperatures_f.get(layer)
            if value is None:
                continue
            kept[layer] = value
        self.latest_temperatures_f = scrub_and_fill_store_temps(
            kept, self._store_layers, HCN.store_cold_pipe
        )

    def last_real_value(self, channel_name: str) -> Optional[int]:
        """The channel's last reading that carried a value, whatever its
        age: the latest value when there is one, else the value a flush
        cleared. None for a channel never read."""
        latest = self.latest_channel_values.get(channel_name)
        if latest is not None:
            return latest
        return self.last_real_channel_values.get(channel_name)

    def flush_recent_readings(self):
        self.recent_channel_values = {ch.Name: [] for ch in self.my_channels}
        self.recent_channel_unix_ms = {ch.Name: [] for ch in self.my_channels}
        self.recent_fsm_reports = {}
        self.recent_machine_states = {}

    def make_channel_readings(self, ch: DataChannel) -> Optional[ChannelReadings]:
        if ch in self.my_channels:
            if len(self.recent_channel_values[ch.Name]) == 0:
                return None
            return ChannelReadings(
                ChannelName=ch.Name,
                ValueList=self.recent_channel_values[ch.Name],
                ScadaReadTimeUnixMsList=self.recent_channel_unix_ms[ch.Name],
            )
        else:
            return None

    @property
    def my_reported_channels(self) -> list[Union[DataChannel, DerivedChannel]]:
        """
        Channels that should be included in reports.
        """
        return [
            ch for ch in self.my_channels
            if ch.Name not in self.layout.unreported_channels
        ]

    def make_report(self, slot_start_seconds: int) -> Report:
        channel_reading_list = []
        for ch in self.my_reported_channels:
            channel_readings = self.make_channel_readings(ch)
            if channel_readings:
                channel_reading_list.append(channel_readings)

        return Report(
            FromGNodeAlias=self.layout.scada_g_node_alias,
            FromGNodeInstanceId=self.layout.scada_g_node_id,
            AboutGNodeAlias=self.layout.terminal_asset_g_node_alias,
            SlotStartUnixS=slot_start_seconds,
            SlotDurationS=self.settings.seconds_per_report,
            ChannelReadingList=channel_reading_list,
            StateList=list(self.recent_machine_states.values()),
            FsmReportList=list(self.recent_fsm_reports.values()),
            MessageCreatedMs=int(time.time() * 1000),
            Id=str(uuid.uuid4()),
        )

    def capture_seconds(self, ch: Union[DataChannel, DerivedChannel]) -> int:
        """The period a channel's value is fresh for: a data channel's capture
        period; a derived channel's emit period, or for one that emits on a
        trigger, the longest period among the inputs it is derived from."""
        if ch.Name not in self.seconds_by_channel:
            self.seconds_by_channel = {
                name: tuning.CapturePeriodS
                for name, tuning in self.layout.capture_tuning_by_channel.items()
            }
            for s in self.my_derived_channels:
                self.seconds_by_channel[s.Name] = self.derived_seconds(s)
        return self.seconds_by_channel[ch.Name]

    def derived_seconds(self, dc: DerivedChannel) -> int:
        if dc.EmitPeriodS is not None:
            return dc.EmitPeriodS
        inputs = [
            self.derived_seconds(self.layout.derived_channels[name])
            if name in self.layout.derived_channels
            else self.layout.capture_tuning_by_channel[name].CapturePeriodS
            for name in dc.InputChannelNames
        ]
        return max(inputs)

    def flatlined(self, ch: Union[DataChannel, DerivedChannel]) -> bool:
        if self.latest_channel_unix_ms[ch.Name] is None:
            return True
        # nyquist
        nyquist = 2.1  # https://en.wikipedia.org/wiki/Nyquist_frequency
        if (
            time.time() - (self.latest_channel_unix_ms[ch.Name] / 1000)
            > self.capture_seconds(ch) * nyquist
        ):
            return True
        return False

    def unknown_channels(self) -> UnknownChannels:
        """Channels with no value or a stale one. A disabled channel is
        neither: the layout says the house cannot serve it yet."""
        no_value = [
            ch.Name for ch in self.my_reported_channels
            if self.latest_channel_values[ch.Name] is None
        ]
        stale = [
            ch.Name for ch in self.my_reported_channels
            if self.latest_channel_values[ch.Name] is not None and self.flatlined(ch)
        ]
        return UnknownChannels(no_value=no_value, stale=stale)

    def make_snapshot(self) -> SnapshotSpaceheat:
        latest_reading_list = []

        for ch in self.my_channels:
            if not self.flatlined(ch):
                latest_reading_list.append(
                    SingleReading(
                        ChannelName=ch.Name,
                        Value=self.latest_channel_values[ch.Name],
                        ScadaReadTimeUnixMs=self.latest_channel_unix_ms[ch.Name],
                    )
                )
        return SnapshotSpaceheat(
            FromGNodeAlias=self.layout.scada_g_node_alias,
            FromGNodeInstanceId=self.layout.scada_g_node_id,
            SnapshotTimeUnixMs=int(time.time() * 1000),
            LatestReadingList=latest_reading_list,
            LatestStateList=list(self.latest_machine_state.values()),
        )
