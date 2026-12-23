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
HEAT_PUMP_DOWN_FILE = "heat-pump-down.json"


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


class HeatPumpFailure(NamedTuple):
    """The latest failure of a heat pump that is down."""

    failed_unix_s: float
    failure: str
    """What the heat pump did not do, as the heat pump monitor words it."""


def load_heat_pump_failure(settings: ScadaSettings) -> Optional[HeatPumpFailure]:
    """The failure of a heat pump that was down when the scada last ran;
    None when it was not, or when the file cannot be read."""
    path = Path(settings.paths.data_dir) / HEAT_PUMP_DOWN_FILE
    try:
        saved = json.loads(path.read_text())
        return HeatPumpFailure(float(saved["FailedUnixS"]), str(saved["Failure"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save_heat_pump_failure(settings: ScadaSettings, failure: HeatPumpFailure) -> None:
    write_text_atomically(
        Path(settings.paths.data_dir) / HEAT_PUMP_DOWN_FILE,
        json.dumps({"FailedUnixS": int(failure.failed_unix_s), "Failure": failure.failure}, indent=2) + "\n",
    )


def clear_heat_pump_failure(settings: ScadaSettings) -> None:
    (Path(settings.paths.data_dir) / HEAT_PUMP_DOWN_FILE).unlink(missing_ok=True)


class UnknownChannels(NamedTuple):
    """The data channels the scada holds no usable value for."""

    no_value: list[str]
    """Names of channels with no latest value: never read, or flushed."""
    stale: list[str]
    """Names of channels whose latest value is older than the flatline bound."""


class ScadaData:
    CONVERSION_WARNING_REPEAT_S = 24 * 3600
    """How often a sensor whose value keeps failing to convert to a
    temperature is reported again."""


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
        # Each channel's latest raw value and the time the scada read it.
        # Private: record_latest is the only writer, so the two stay in step
        # and latest_temperatures_f follows them. Read through latest_value
        # and latest_read_unix_ms.
        self._latest_channel_values: Dict[str, int | None] = {
            ch.Name: None for ch in self.my_channels
        }
        self._latest_channel_unix_ms: Dict[str, int | None] = {
            ch.Name: None for ch in self.my_channels
        }
        # The value a flush cleared from the latest values, by channel
        # name; read through last_real_value.
        self.last_real_channel_values: Dict[str, int] = {}
        self.latest_temperatures_f: Dict[str, float] = {}
        self._temperature_channels = set(temperature_channel_names(hardware_layout))
        self._store_layers = store_layer_names(hardware_layout.store_tanks)
        self._store_layer_set = set(self._store_layers)
        # Store layer readings as converted, before the scrub and fill: the
        # only source the store layers of latest_temperatures_f are rebuilt
        # from, so a filled value is never mistaken for a reading.
        self._store_readings_f: Dict[str, float] = {}
        # Channels whose last value did not convert to a temperature, with
        # when the failure was last reported (unix seconds). A failure is
        # reported when the channel first fails, then again every
        # CONVERSION_WARNING_REPEAT_S while it keeps failing; one good
        # conversion clears the channel.
        self._unconvertible_since_warned: Dict[str, float] = {}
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
        # The derived generator stores two heating forecasts from the same
        # load forecast. heating_forecast is the house as forecast: the leaf
        # ally and cold watch read it, and the LTN gets it.
        # local_control_heating_forecast has the load raised by the ops
        # word's LoadOverestimationPercent, and only local control (and the
        # usable and required energy channels it reads) uses it.
        self.heating_forecast: HeatingForecast | None = None
        self.local_control_heating_forecast: HeatingForecast | None = None
        # The usable energy (Wh) on heating_forecast, for the cold watch's
        # stores-empty check. The derived generator sets it each time it
        # publishes the usable-energy channel, which is on local control's
        # forecast. Not a channel: nothing outside this process reads it.
        self.unboosted_usable_energy_wh: int | None = None
        # True from the heat pump failing to run when called until it is
        # seen running, across restarts. Local control's heat pump monitor
        # writes it on each pass; the scada refuses dispatch while it holds.
        self.heat_pump_down: bool = False
        self.recent_fsm_reports = {}
        self.flush_recent_readings()

    def get_my_data_channels(self) -> List[DataChannel]:
        return list(self.layout.data_channels.values())
    
    def get_my_derived_channels(self) -> List[DerivedChannel]:
        return list(self.layout.derived_channels.values())

    def latest_value(self, channel_name: str, default: int | None = None) -> int | None:
        """The channel's latest raw value; `default` for a channel the scada
        does not track. None when the channel has no value yet or was
        flushed."""
        return self._latest_channel_values.get(channel_name, default)

    def latest_read_unix_ms(self, channel_name: str) -> int | None:
        """When the scada read the channel's latest value; None when it has
        none."""
        return self._latest_channel_unix_ms.get(channel_name)

    def record_latest(
        self, channel_name: str, value: int | None, read_unix_ms: int | None
    ) -> list[str]:
        """Record a channel's latest raw value and the time the scada read it.

        The only way to change either. A temperature channel's Fahrenheit
        key is updated in the same call: a value converts and replaces that
        key, None drops it, and a store layer re-runs the store scrub.
        Returns a note when conversion fails (see _update_temperature).
        """
        self._latest_channel_values[channel_name] = value
        self._latest_channel_unix_ms[channel_name] = read_unix_ms
        return self._update_temperature(channel_name)

    def channel_has_value(self, channel: str) -> bool:
        return self.latest_value(channel) is not None

    def flush_channel_from_latest(self, channel_name: str) -> None:
        """
        A data channel has flatlined; set its value and read time to None
        """
        latest = self.latest_value(channel_name)
        if latest is not None:
            print(f"Channel {channel_name} flatlined - removing from snapshots!")
            self.last_real_channel_values[channel_name] = latest
        self.record_latest(channel_name, None, None)

    def _update_temperature(self, channel_name: str) -> list[str]:
        """Set or drop this one key in latest_temperatures_f, from the
        channel's latest raw value. Called by record_latest only.

        A value converts and replaces that key. None, or a value that does
        not convert, drops it. A store layer's reading is kept apart in
        _store_readings_f; the store layers of the shared dict are then
        rebuilt from those readings, scrubbed, and filled from below; a
        store cold pipe reading re-runs that pass as well. The
        dict is kept sorted by channel name. Any other channel is ignored.
        Returns a note the first time a channel's value fails to convert,
        then again every CONVERSION_WARNING_REPEAT_S while it keeps failing;
        a good conversion resets the channel."""
        if channel_name not in self._temperature_channels:
            return []
        notes: list[str] = []
        is_store_layer = channel_name in self._store_layer_set
        self.latest_temperatures_f = dict(self.latest_temperatures_f)
        target =self._store_readings_f if is_store_layer else self.latest_temperatures_f
        raw = self.latest_value(channel_name)
        if raw is None:
            target.pop(channel_name, None)
        else:
            try:
                temperature = self.layout.channel_registry.temperature(channel_name, raw)
            except Exception as e:
                now = time.time()
                last_warned = self._unconvertible_since_warned.get(channel_name)
                if last_warned is None:
                    self._unconvertible_since_warned[channel_name] = now
                    notes.append(f"Temperature conversion failed for {channel_name}: {e}")
                elif now - last_warned >= self.CONVERSION_WARNING_REPEAT_S:
                    self._unconvertible_since_warned[channel_name] = now
                    notes.append(
                        f"Temperature conversion still failing for {channel_name}: {e}"
                    )
                target.pop(channel_name, None)
            else:
                self._unconvertible_since_warned.pop(channel_name, None)
                target[channel_name] = round(temperature.f, 1)
        if is_store_layer or channel_name == HCN.store_cold_pipe:
            # The store cold pipe fills the bottom-most missing layer, so a
            # change there re-runs the store pass too.
            self._rescrub_store()
        self.latest_temperatures_f = dict(sorted(self.latest_temperatures_f.items()))
        return notes

    def _rescrub_store(self) -> None:
        """Rebuild the store layers of latest_temperatures_f from the store
        readings alone, then scrub and fill. A value an earlier pass filled
        in is never carried forward as a reading."""
        rebuilt = {
            name: value
            for name, value in self.latest_temperatures_f.items()
            if name not in self._store_layer_set
        }
        rebuilt.update(self._store_readings_f)
        self.latest_temperatures_f = scrub_and_fill_store_temps(
            rebuilt, self._store_layers, HCN.store_cold_pipe
        )

    def last_real_value(self, channel_name: str) -> Optional[int]:
        """The channel's last reading that carried a value, whatever its
        age: the latest value when there is one, else the value a flush
        cleared. None for a channel never read."""
        latest = self.latest_value(channel_name)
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
        if self._latest_channel_unix_ms[ch.Name] is None:
            return True
        # nyquist
        nyquist = 2.1  # https://en.wikipedia.org/wiki/Nyquist_frequency
        if (
            time.time() - (self._latest_channel_unix_ms[ch.Name] / 1000)
            > self.capture_seconds(ch) * nyquist
        ):
            return True
        return False

    def unknown_channels(self) -> UnknownChannels:
        """Channels with no value or a stale one. A disabled channel is
        neither: the layout says the house cannot serve it yet."""
        no_value = [
            ch.Name for ch in self.my_reported_channels
            if self._latest_channel_values[ch.Name] is None
        ]
        stale = [
            ch.Name for ch in self.my_reported_channels
            if self._latest_channel_values[ch.Name] is not None and self.flatlined(ch)
        ]
        return UnknownChannels(no_value=no_value, stale=stale)

    def make_snapshot(self) -> SnapshotSpaceheat:
        latest_reading_list = []

        for ch in self.my_channels:
            if not self.flatlined(ch):
                latest_reading_list.append(
                    SingleReading(
                        ChannelName=ch.Name,
                        Value=self._latest_channel_values[ch.Name],
                        ScadaReadTimeUnixMs=self._latest_channel_unix_ms[ch.Name],
                    )
                )
        return SnapshotSpaceheat(
            FromGNodeAlias=self.layout.scada_g_node_alias,
            FromGNodeInstanceId=self.layout.scada_g_node_id,
            SnapshotTimeUnixMs=int(time.time() * 1000),
            LatestReadingList=latest_reading_list,
            LatestStateList=list(self.latest_machine_state.values()),
        )
