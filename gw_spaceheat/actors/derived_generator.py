import time
import asyncio
import uuid
import aiohttp
from dataclasses import dataclass
from enum import StrEnum, auto
from typing import Callable, Optional, Protocol, Sequence
from result import Ok, Result
from datetime import datetime, timedelta
from pathlib import Path
from gwproto import Message

from gwsproto.data_classes.sh_node import ShNode
from gwproactor import MonitoredName
from gwproactor.message import PatInternalWatchdogMessage

import tou_schedule
from actors.hydronic.shared import buffer_fresh, near_term_rswt_f
from actors.sh_node_actor import ShNodeActor
from tou_schedule import Window
from gwsproto.data_classes.derived_channel import DerivedChannel
from gwsproto.data_classes.hydronic_layout import CIRCULATOR_RUNNING_THRESHOLD
from gwsproto.conversions.temperature import convert_temp_to_f
from gwsproto.enums import (
    MainAutoState, Unit, HeatCallInterpretation, TelemetryName,
    SeasonalStorageMode, ServiceMode, TouPeriod
)
from gwsproto.named_types import (
    HeatingForecast, LinearOneDimensionalCalibration,
    RequiredEnergyLayered,
    ChannelReadings, SingleReading, SyncedReadings,
    UsableEnergyLayered
)
from gwsproto.names.hydronic_spaceheat.channel_names import HydronicSpaceheatChannelNames as HCN
from heating_curve import LoadHistory, delta_t_f, load_forecast_kwh, room_temp_f, rswt_f, warmest_setpoint_f
from house_deficit import (
    RESET_WINDOW_S,
    DeficitConfig,
    HeatCallHistory,
    carried_deficit_kwh,
    load_deficit,
    missing_heat_kwh,
    raised_rswt_f,
    rho,
    save_deficit,
    should_reset,
    zone_floor_kwh,
)
from scada_app_interface import ScadaAppInterface
from weather_source import FORECAST_HOURS, ForecastPair


class SetpointPhase(StrEnum):
    Unknown = auto()
    LastHeatCallEndTemp = auto()
    SuspectZoneBelowSetpoint = auto()
    SuspectZoneAboveSetpoint = auto()


@dataclass
class SimpleFallingEdgeSetpointState:
    gw_temp_name: str
    heat_call_name: str
    phase: SetpointPhase = SetpointPhase.Unknown
    setpoint_f: float | None = None
    latest_gw_temp_f: float | None = None
    heat_call_active: bool | None = None
    last_emitted_setpoint_f: float = 1e9


class DerivedHandler(Protocol):
    def __call__(
        self,
        dc: DerivedChannel,
        payload: SingleReading | None = None,
    ) -> None: ...

# A DataChannel encodes its unit as a TelemetryName and a DerivedChannel as a
# Unit; these pairs are the same encoding under two names.
EQUIVALENT_UNIT: dict[TelemetryName, Unit] = {TelemetryName.GpmTimes100: Unit.GpmX100}

ROLLING_DIST_ENERGY_INPUTS = (
    HCN.dist_flow,
    HCN.dist_swt,
    HCN.dist_rwt,
)


def as_unit(encoding: Unit | TelemetryName) -> Unit | TelemetryName:
    if isinstance(encoding, TelemetryName):
        return EQUIVALENT_UNIT.get(encoding, encoding)
    return encoding


class DerivedGenerator(ShNodeActor):
    MAIN_LOOP_SLEEP_SECONDS = 60
    ROLLING_DIST_WINDOW_MINUTES = 60
    SETPOINT_LOG_S = 600

    def __init__(self, name: str, services: ScadaAppInterface):
        super().__init__(name, services)
        self._stop_requested: bool = False
        self.elec_assigned_amount = None
        self.previous_time = None
        self.last_evaluated_strategy = 0
        self.first_required_energy_update_done: bool = False

    
        self.log(f"self.timezone: {self.timezone}")
        self.log(f"Heating curve: {self.ops.HeatingCurve}")
        self.weather_forecast: Optional[ForecastPair] = None
        self.load_history = LoadHistory()

        self.strategy_handlers: dict[str, DerivedHandler] = {
            "identity": self.handle_identity,
            "affine": self.handle_affine,
            "sum": self.handle_sum,
            "difference": self.handle_difference,
            "heat-call": self.handle_heat_call,
            "circulator-running": self.handle_circulator_running,
            "simple-falling-edge-setpoint": self.handle_simple_falling_edge_setpoint,
            "system-model": self.handle_system_model,
            "rolling-dist-energy": self.handle_rolling_dist_energy_input,
            "house-deficit": self.handle_house_deficit_input,
            "near-term-rswt": self.handle_near_term_rswt,
        }

        self.derived_by_input: dict[str, list[DerivedChannel]] = {}
        # circulator-running channel -> its threshold, in its input's unit
        self.running_threshold: dict[str, int] = {}
        self.system_models: list[DerivedChannel] = []
        self.rolling_dist_energy_channels: list[DerivedChannel] = []
        self.house_deficit_channels: list[DerivedChannel] = []
        self.near_term_rswt_channels: list[DerivedChannel] = []
        self.heat_call_history = HeatCallHistory()
        self.deficit_config = self._deficit_config()
        self.deficit_file = Path(f"{self.settings.paths.data_dir}/house_deficit.json")
        # The deficit now, in distribution kWh: what the hour under way
        # started with (0 since a reset) plus the heat missing since, counted
        # up to the minute starting at _deficit_counted_until_s.
        self.deficit_kwh: float = load_deficit(self.deficit_file, self.services.clock.now()) or 0.0
        self._deficit_hour_s: int | None = None
        self._deficit_hour_start_kwh: float = 0.0
        self._deficit_missing_kwh: float = 0.0
        self._deficit_counted_until_s: int = 0
        # The load forecast for each hour under way (heat pump thermal kWh,
        # not overestimated), and the deficit's change over the hour that
        # last ended, for the load history.
        self._load_est_kwh_by_hour: dict[int, float] = {}
        self._deficit_carry_kwh: float = 0.0
        self._rolling_dist_buffers: dict[str, list[tuple[int, int]]] = {
            ch: [] for ch in ROLLING_DIST_ENERGY_INPUTS
        }
        self._rolling_dist_last: dict[str, tuple[int, int]] = {}
        self._rolling_dist_minute_wh: dict[int, float] = {}
        self._rolling_dist_integrated_until_ms: int | None = None
        self.simple_falling_edge_setpoint_states: dict[str, SimpleFallingEdgeSetpointState] = {}
        self.last_emitted: dict[str, int] = {}
        self.next_period_boundary_ts: dict[str, float] = {} # channel name, unix seconds
        self.next_setpoint_log_ts: float | None = None
        self.init_derived_channels()

    def derived_channels_created(self) -> set[str]:
        """The derived channels this actor makes: the layout's derived
        channels it is named creator of, whose strategy it has a handler
        for, and that are not disabled."""
        return {
            dc.Name
            for dc in self.layout.derived_channels.values()
            if dc.CreatedByNodeName == self.name
            and dc.Strategy in self.strategy_handlers
            and not self.layout.channel_disabled(dc.Name)
        }

    def init_derived_channels(self) -> None:

        for dc in self.layout.derived_channels.values():

            # transactive-power is the power meter's and never this actor's
            if dc.CreatedByNodeName != self.name:
                continue
            # A disabled DerivedChannel is never computed: the house cannot
            # serve one of its inputs yet
            if self.layout.channel_disabled(dc.Name):
                continue

            handler = self.strategy_handlers.get(dc.Strategy)
            if handler is None:
                raise RuntimeError(
                    f"DerivedGenerator does not support strategy '{dc.Strategy}' "
                    f"(channel '{dc.Name}')"
                )

            if dc.InputChannelNames:
                for ch in dc.InputChannelNames:
                    self.derived_by_input.setdefault(ch, []).append(dc)
                if dc.Strategy == "circulator-running":
                    in_unit = self.layout.channel_registry.unit(dc.InputChannelNames[0])
                    param = CIRCULATOR_RUNNING_THRESHOLD.get(in_unit)  # type: ignore[arg-type]
                    if param is None or dc.Parameters is None or param not in dc.Parameters:
                        raise RuntimeError(
                            f"circulator-running DerivedChannel '{dc.Name}' reads "
                            f"'{dc.InputChannelNames[0]}' ({in_unit}) and needs "
                            f"Parameters.{param or 'ThresholdW or ThresholdMicroAmps'}"
                        )
                    self.running_threshold[dc.Name] = dc.Parameters[param]
            elif dc.Strategy == "near-term-rswt":
                if dc.OutputUnit != Unit.FahrenheitX100:
                    raise RuntimeError(
                        f"Near-term-rswt DerivedChannel '{dc.Name}' must use "
                        f"OutputUnit FahrenheitX100, not {dc.OutputUnit}"
                    )
                self.near_term_rswt_channels.append(dc)
            else:
                self.system_models.append(dc)

            if dc.Strategy == "affine":
                params = dc.Parameters
                if params is None:
                    raise RuntimeError(
                        f"Affine DerivedChannel '{dc.Name}' is missing Parameters"
                    )
                try:
                    LinearOneDimensionalCalibration.model_validate(
                        params["Calibration"]
                    )
                except Exception as e:
                    raise RuntimeError(
                        f"DerivedGenerator only supports "
                        f"linear.one.dimensional.calibration for affine channels. "
                        f"Channel '{dc.Name}' invalid: {e}"
                    )
                in_unit = self.layout.channel_registry.unit(dc.InputChannelNames[0])
                if in_unit is None:
                    raise RuntimeError(
                    f"No unit registered for input channel '{dc.InputChannelNames[0]}' "
                    f"(required by affine DerivedChannel '{dc.Name}')"
                )
                try:
                    convert_temp_to_f(0, in_unit)
                except ValueError:
                    raise RuntimeError("DerivedGenerator only handles temp-based affine conversions now")
                if dc.OutputUnit != Unit.FahrenheitX100:
                    raise RuntimeError(f"DerivedGenerator only handles affine conversions with output unit"
                                    f" FahrenheitX100, not {dc.OutputUnit}")
            elif dc.Strategy == "sum":
                if not dc.InputChannelNames:
                    raise RuntimeError(
                        f"Sum DerivedChannel '{dc.Name}' requires InputChannelNames"
                    )
                in_units = {
                    as_unit(unit) if unit is not None else None
                    for unit in (
                        self.layout.channel_registry.unit(ch) for ch in dc.InputChannelNames
                    )
                }
                if None in in_units:
                    raise RuntimeError(
                        f"Sum DerivedChannel '{dc.Name}' has an input channel with no "
                        f"registered unit"
                    )
                if len(in_units) != 1:
                    raise RuntimeError(
                        f"Sum DerivedChannel '{dc.Name}' requires its inputs to share one "
                        f"unit (got {in_units}); summing differing units is undefined"
                    )
            elif dc.Strategy == "difference":
                if len(dc.InputChannelNames) != 2:
                    raise RuntimeError(
                        f"Difference DerivedChannel '{dc.Name}' requires exactly two "
                        f"InputChannelNames (minuend, subtrahend); got "
                        f"{len(dc.InputChannelNames)}"
                    )
                in_units = {
                    as_unit(unit) if unit is not None else None
                    for unit in (
                        self.layout.channel_registry.unit(ch) for ch in dc.InputChannelNames
                    )
                }
                if None in in_units:
                    raise RuntimeError(
                        f"Difference DerivedChannel '{dc.Name}' has an input channel with "
                        f"no registered unit"
                    )
                if len(in_units) != 1:
                    raise RuntimeError(
                        f"Difference DerivedChannel '{dc.Name}' requires its inputs to "
                        f"share one unit (got {in_units}); subtracting differing units is "
                        f"undefined"
                    )
            elif dc.Strategy == "simple-falling-edge-setpoint":
                self.init_simple_falling_edge_setpoint_channel(dc)
            elif dc.Strategy == "rolling-dist-energy":
                if tuple(dc.InputChannelNames) != ROLLING_DIST_ENERGY_INPUTS:
                    raise RuntimeError(
                        f"Rolling-dist-energy DerivedChannel '{dc.Name}' must declare "
                        f"InputChannelNames {ROLLING_DIST_ENERGY_INPUTS!r}"
                    )
                if dc.OutputUnit != Unit.WattHours:
                    raise RuntimeError(
                        f"Rolling-dist-energy DerivedChannel '{dc.Name}' must use "
                        f"OutputUnit WattHours, not {dc.OutputUnit}"
                    )
                self.rolling_dist_energy_channels.append(dc)
            elif dc.Strategy == "house-deficit":
                if list(dc.InputChannelNames) != [HCN.last_hour_dist_energy]:
                    raise RuntimeError(
                        f"House-deficit DerivedChannel '{dc.Name}' must declare "
                        f"InputChannelNames [{HCN.last_hour_dist_energy!r}]"
                    )
                if dc.OutputUnit != Unit.WattHours:
                    raise RuntimeError(
                        f"House-deficit DerivedChannel '{dc.Name}' must use "
                        f"OutputUnit WattHours, not {dc.OutputUnit}"
                    )
                self.house_deficit_channels.append(dc)

        # 4) Final sanity check: every DerivedChannel must be reachable
        handled = set()
        for dcs in self.derived_by_input.values():
            handled.update(dcs)
        
        handled.update(self.system_models)
        handled.update(self.near_term_rswt_channels)
        handled_names = {dc.Name for dc in handled}
        expected = {
            dc.Name
            for dc in self.layout.derived_channels.values()
            if dc.CreatedByNodeName == self.name
            and not self.layout.channel_disabled(dc.Name)
        }

        missing = expected - handled_names
        if missing:
            raise RuntimeError(
                "DerivedGenerator has DerivedChannels it will never emit:\n"
                + "\n".join(missing)
            )

    def init_simple_falling_edge_setpoint_channel(self, dc: DerivedChannel) -> None:
        if dc.OutputUnit != Unit.FahrenheitX100:
            raise RuntimeError(
                f"Simple falling-edge setpoint channel '{dc.Name}' must use "
                f"OutputUnit FahrenheitX100, not {dc.OutputUnit}"
            )
        if len(dc.InputChannelNames) != 2:
            raise RuntimeError(
                f"Simple falling-edge setpoint channel '{dc.Name}' must declare "
                "exactly two InputChannelNames: [gw-temp, heat-call]"
            )

        gw_temp_name, heat_call_name = dc.InputChannelNames
        in_unit = self.layout.channel_registry.unit(gw_temp_name)
        if in_unit is None:
            raise RuntimeError(
                f"No unit registered for input channel '{gw_temp_name}' "
                f"(required by simple falling-edge setpoint channel '{dc.Name}')"
            )
        try:
            convert_temp_to_f(0, in_unit)
        except ValueError as e:
            raise RuntimeError(
                f"Simple falling-edge setpoint channel '{dc.Name}' requires a "
                f"temperature input, but '{gw_temp_name}' uses {in_unit}"
            ) from e

        heat_call_dc = self.layout.derived_channels.get(heat_call_name)
        if heat_call_dc is None or heat_call_dc.Strategy != "heat-call":
            raise RuntimeError(
                f"Simple falling-edge setpoint channel '{dc.Name}' requires a "
                f"heat-call DerivedChannel as its second input, not '{heat_call_name}'"
            )

        self.simple_falling_edge_setpoint_states[dc.Name] = SimpleFallingEdgeSetpointState(
            gw_temp_name=gw_temp_name,
            heat_call_name=heat_call_name,
        )
        self.log(f"Initialized simple falling-edge setpoint channel '{dc.Name}'")

    def handle_identity(self, dc: DerivedChannel, payload: SingleReading | None = None) -> None:
        """Returns the identical data: unchanged when the input carries the
        OutputUnit's encoding, else converted (temperatures to FahrenheitX100)."""
        if payload is None:
            return

        in_unit = self.layout.channel_registry.unit(payload.ChannelName)
        assert in_unit

        if as_unit(in_unit) == dc.OutputUnit:
            value = payload.Value
        else:
            value = int(convert_temp_to_f(payload.Value, in_unit) * 100)

        self.emit_derived(
            SingleReading(
                ChannelName=dc.Name,
                Value=value,
                ScadaReadTimeUnixMs=payload.ScadaReadTimeUnixMs
            )
        )

    def handle_affine(self, dc: DerivedChannel, payload: SingleReading | None = None) -> None:
        """
        Apply a one-dimensional affine transformation to a single input reading.

        This handler:
        - Converts the raw input value to a physical float (based on input unit)
        - Applies y = M*x + B using LinearOneDimensionalCalibration
        - Converts the result to the DerivedChannel's OutputUnit
        - Emits a SingleReading for the derived channel

        Emission semantics are governed by dc.EmissionMethod (typically OnTrigger).
        """
        if payload is None:
            return

        assert dc.Parameters # enforced in axioms for DerivedChannelGt

        calib = LinearOneDimensionalCalibration.model_validate(
                dc.Parameters["Calibration"]
            )
        in_unit = self.layout.channel_registry.unit(payload.ChannelName)
        assert in_unit
        x = convert_temp_to_f(payload.Value, in_unit)

        if x is None:
            return

        # v001 calibration: B is an integer in the OutputUnit (FahrenheitX100)
        # scaling, so apply M to the FahrenheitX100-scaled input and add B there.
        assert dc.OutputUnit == Unit.FahrenheitX100
        temp_x100 = int(calib.M * (x * 100) + calib.B)
        self.emit_derived(
            SingleReading(
                ChannelName=dc.Name,
                Value=temp_x100,
                ScadaReadTimeUnixMs=payload.ScadaReadTimeUnixMs
            )
        )

    def handle_difference(self, dc: DerivedChannel, payload: SingleReading | None = None) -> None:
        """Emit dc.Name = InputChannelNames[0] - InputChannelNames[1] (minuend minus
        subtrahend), from the latest values of both.

        Used for the derived sieg-send-flow on a Siegenthaler-loop house that
        measures primary-flow (e.g. beech): sieg-send-flow = primary-flow - sieg-flow.
        Same firing rule as handle_sum: fires when EITHER input arrives, reads the
        fresh payload value plus the cached latest of the other, and emits nothing
        until both have been seen. Inputs share one unit (enforced in
        init_derived_channels), so the difference is a straight integer subtract.
        """
        if payload is None:
            return
        values = []
        for ch_name in dc.InputChannelNames:
            if ch_name == payload.ChannelName:
                value = payload.Value
            else:
                value = self.data.latest_value(ch_name)
            if value is None:
                return  # not every input available yet
            values.append(value)
        minuend, subtrahend = values
        self.emit_derived(
            SingleReading(
                ChannelName=dc.Name,
                Value=minuend - subtrahend,
                ScadaReadTimeUnixMs=payload.ScadaReadTimeUnixMs,
            ),
        )

    def handle_sum(self, dc: DerivedChannel, payload: SingleReading | None = None) -> None:
        """Emit dc.Name = sum of the latest values of dc.InputChannelNames.

        Used for the derived primary-flow on a Siegenthaler-loop house (e.g. maple):
        primary-flow = sieg-send + sieg-flow. The handler fires when ANY input arrives
        (the channel is registered under each InputChannelName); it reads the fresh
        payload value plus the cached latest of the other inputs, and waits — emitting
        nothing — until every input has been seen at least once. Inputs and OutputUnit
        share one unit (enforced in init_derived_channels), so the sum is a straight
        integer add in that unit.
        """
        if payload is None:
            return
        total = 0
        for ch_name in dc.InputChannelNames:
            if ch_name == payload.ChannelName:
                value = payload.Value
            else:
                value = self.data.latest_value(ch_name)
            if value is None:
                return  # not every input available yet
            total += value
        self.emit_derived(
            SingleReading(
                ChannelName=dc.Name,
                Value=total,
                ScadaReadTimeUnixMs=payload.ScadaReadTimeUnixMs,
            ),
        )

    @staticmethod
    def _next_period_boundary(now: float, period: int) -> float:
        return ((int(now) // period) + 1) * period

    def _advance_period_boundary(self, dc_name: str, now: float, period: int) -> None:
        """Advance a channel's period boundary in whole `period` steps until it is
        in the future, so a gap in input readings yields one emission rather than
        a burst of catch-up emissions on subsequent readings."""
        while self.next_period_boundary_ts[dc_name] <= now:
            self.next_period_boundary_ts[dc_name] += period

    def log_setpoints(self, now: float) -> None:
        """One line every SETPOINT_LOG_S, on the clock's boundary, with every
        zone's learned setpoint, room temperature, heat call and phase."""
        if self.next_setpoint_log_ts is not None and now < self.next_setpoint_log_ts:
            return
        self.next_setpoint_log_ts = self._next_period_boundary(now, self.SETPOINT_LOG_S)
        parts: list[str] = []
        for name, st in self.simple_falling_edge_setpoint_states.items():
            setpoint = "n/a" if st.setpoint_f is None else f"{st.setpoint_f:.1f} F"
            room = "n/a" if st.latest_gw_temp_f is None else f"{st.latest_gw_temp_f:.1f} F"
            call = "n/a" if st.heat_call_active is None else ("on" if st.heat_call_active else "off")
            parts.append(f"{name} {setpoint} (room {room}, call {call}, {st.phase.name})")
        self.log("Setpoints: " + "; ".join(parts))

    def handle_heat_call(self, dc: DerivedChannel, payload: SingleReading | None = None) -> None:
        """
        Derive and emit a binary heat-call signal from a single raw input reading.

        The semantic interpretation of the raw value is determined by the
        HeatCallInterpretation enum declared in dc.Parameters["Interpretation"].

        Emits a SingleReading for the derived channel whenever an input reading
        is received. Logs transitions when the heat-call state changes.
        """
        if payload is None:
            return

        assert dc.Parameters is not None
        assert dc.EmitPeriodS is not None
        interp = HeatCallInterpretation(dc.Parameters.get("Interpretation"))
        threshold = dc.Parameters.get("Threshold")

        value = self.heat_call_value(payload.Value, interp, threshold)
        self.heat_call_history.record(dc.Name, payload.ScadaReadTimeUnixMs, value)
        heat_call_reading = SingleReading(
            ChannelName=dc.Name,
            Value=value,
            ScadaReadTimeUnixMs=payload.ScadaReadTimeUnixMs,
        )
        
        now = time.time()
    
        last = self.last_emitted.get(dc.Name)
        changed = (last is None or value != last)

        # Periodic emission (boundary-aligned)
        period = dc.EmitPeriodS
        next_ts = self.next_period_boundary_ts.get(dc.Name)

        if next_ts is None:
            # First time seeing this channel → align to next boundary
            next_ts = self._next_period_boundary(now, period)
            self.next_period_boundary_ts[dc.Name] = next_ts

        periodic_due = now >= next_ts

        should_emit = changed or periodic_due

        if should_emit:
            self._send_to(
                self.primary_scada,
                heat_call_reading,
            )
            self.last_emitted[dc.Name] = value

            if periodic_due:
                self._advance_period_boundary(dc.Name, now, period)

        self._dispatch_derived_input(heat_call_reading)

    def handle_circulator_running(
        self, dc: DerivedChannel, payload: SingleReading | None = None
    ) -> None:
        """Emit 1 while the circulator's input (its power or CT current)
        exceeds the threshold held for it in the input's unit and 0
        otherwise: on every change and on the period boundary."""
        if payload is None:
            return

        assert dc.EmitPeriodS is not None
        value = 1 if payload.Value > self.running_threshold[dc.Name] else 0

        now = time.time()
        last = self.last_emitted.get(dc.Name)
        changed = last is None or value != last

        period = dc.EmitPeriodS
        next_ts = self.next_period_boundary_ts.get(dc.Name)
        if next_ts is None:
            next_ts = self._next_period_boundary(now, period)
            self.next_period_boundary_ts[dc.Name] = next_ts
        periodic_due = now >= next_ts

        if not (changed or periodic_due):
            return
        self.emit_derived(
            SingleReading(
                ChannelName=dc.Name,
                Value=value,
                ScadaReadTimeUnixMs=payload.ScadaReadTimeUnixMs,
            )
        )
        self.last_emitted[dc.Name] = value
        if periodic_due:
            self._advance_period_boundary(dc.Name, now, period)

    def heat_call_value(
            self, 
            in_val: int,
            interpretation: HeatCallInterpretation,
            threshold: int | None = None) -> int:
        """
        Compute the binary heat-call state from a raw input value using a
        HeatCallInterpretation enum.

        Returns:
            1 → calling for heat
            0 → not calling for heat
        """
        match interpretation:
            case HeatCallInterpretation.DigitalZeroIsActive:
                return 1 if in_val == 0 else 0

            case HeatCallInterpretation.DigitalOneIsActive:
                return 1 if in_val == 1 else 0

            case HeatCallInterpretation.GreaterThanThreshold:
                if threshold is None: # should be prevented by axiom, guard anyway
                    return 0 
                return 1 if abs(in_val) > threshold else 0

            case _:
                return 0

    def _latest_gw_temp_f(self, gw_temp_name: str) -> float | None:
        in_unit = self.layout.channel_registry.unit(gw_temp_name)
        assert in_unit is not None
        raw = self.data.latest_value(gw_temp_name)
        if raw is None:
            return None
        return convert_temp_to_f(raw, in_unit)

    def handle_simple_falling_edge_setpoint(self, dc: DerivedChannel, payload: SingleReading | None = None) -> None:
        """
        Derive a zone thermostat setpoint estimate from gw-temp and heat-call.

        The learned value is gw-temp at the falling edge of a heat call. Suspected
        manual setpoint changes are tracked in SetpointPhase without overwriting
        the last learned temperature on the wire.
        """
        if payload is None:
            return

        state = self.simple_falling_edge_setpoint_states[dc.Name]
        gw_temp_name = state.gw_temp_name
        heat_call_name = state.heat_call_name

        if payload.ChannelName not in {gw_temp_name, heat_call_name}:
            return

        assert dc.Parameters is not None
        setpoint_threshold_f = dc.Parameters["SetpointThresholdFX100"] / 100

        if payload.ChannelName == gw_temp_name:
            in_unit = self.layout.channel_registry.unit(payload.ChannelName)
            assert in_unit
            state.latest_gw_temp_f = convert_temp_to_f(payload.Value, in_unit)
        else:
            was_active = state.heat_call_active
            now_active = payload.Value >= 1
            state.heat_call_active = now_active
            # Heat call has just ended -> update the setpoint
            if was_active and not now_active:
                if state.latest_gw_temp_f is None:
                    state.latest_gw_temp_f = self._latest_gw_temp_f(gw_temp_name)
                if state.latest_gw_temp_f is not None:
                    state.setpoint_f = state.latest_gw_temp_f
                    state.phase = SetpointPhase.LastHeatCallEndTemp
                    self.log(f"Setpoint {dc.Name}: learned {state.setpoint_f} F at heat-call end")
                else:
                    self.log(f"Setpoint {dc.Name}: heat-call ended but no gw-temp available to learn setpoint")

        if state.heat_call_active is None:
            latest_heat_call = self.data.latest_value(heat_call_name)
            if latest_heat_call is not None:
                state.heat_call_active = latest_heat_call >= 1

        if state.latest_gw_temp_f is None:
            state.latest_gw_temp_f = self._latest_gw_temp_f(gw_temp_name)

        # Suspected setpoint change
        if state.heat_call_active is not None and state.latest_gw_temp_f is not None:
            if state.setpoint_f is not None and state.phase == SetpointPhase.LastHeatCallEndTemp:
                if (
                    state.heat_call_active
                    and state.latest_gw_temp_f >= state.setpoint_f + setpoint_threshold_f
                ):
                    state.setpoint_f = None
                    state.phase = SetpointPhase.SuspectZoneBelowSetpoint
                elif (
                    not state.heat_call_active
                    and state.latest_gw_temp_f <= state.setpoint_f - setpoint_threshold_f
                ):
                    state.setpoint_f = None
                    state.phase = SetpointPhase.SuspectZoneAboveSetpoint
            
            elif state.phase == SetpointPhase.Unknown:
                if state.heat_call_active:
                    state.phase = SetpointPhase.SuspectZoneBelowSetpoint
                else:
                    state.phase = SetpointPhase.SuspectZoneAboveSetpoint

        assert dc.EmitPeriodS is not None
        period = dc.EmitPeriodS
        now = time.time()
        self.log_setpoints(now)

        if state.setpoint_f is None:
            return

        next_ts = self.next_period_boundary_ts.get(dc.Name)
        if next_ts is None:
            # First time seeing this channel → align to next boundary
            next_ts = self._next_period_boundary(now, period)
            self.next_period_boundary_ts[dc.Name] = next_ts

        periodic_due = now >= next_ts
        # AsyncEmitDelta is expressed in OutputUnit (FahrenheitX100); the
        # setpoint state is in whole degrees F, so scale the threshold by 100.
        async_emit_delta_f = dc.AsyncEmitDelta / 100
        changed = (
            abs(state.last_emitted_setpoint_f - state.setpoint_f)
            > async_emit_delta_f
        )
        should_emit = changed or periodic_due

        if should_emit:
            self.emit_derived(
                SingleReading(
                    ChannelName=dc.Name,
                    Value=int(state.setpoint_f * 100),
                    ScadaReadTimeUnixMs=payload.ScadaReadTimeUnixMs,
                )
            )
            state.last_emitted_setpoint_f = state.setpoint_f
            if periodic_due:
                self._advance_period_boundary(dc.Name, now, period)

    def handle_system_model(
        self,
        dc: DerivedChannel,
        payload: SingleReading | None = None,
    ) -> None:
        """
        Evaluate and emit a DerivedChannel whose value is produced by a
        system-level energy model rather than a direct input reading.
        Currently supported models include:

            - gw0.usable.energy.layered
            - gw0.required.energy.layered

        System-model derived channels:
        - Have no InputChannelNames
        - Are evaluated opportunistically during the main loop
        - Depend on shared system state (e.g. temperatures, forecasts, settings)

        The specific computation performed is determined by the model declared
        in `dc.Parameters["Model"]`. This method:
        - Verifies the model is supported
        - Computes the value using the appropriate internal routine
        - Emits a SingleReading only when the value is well-defined

        If required inputs (e.g. buffer temperatures or heating forecast) are
        unavailable, the method returns silently and no data point is emitted.

        The DerivedGenerator will raise an exception at initialization time if
        it encounters a system-model DerivedChannel whose model it does not
        recognize or cannot handle.
        """
        params = dc.Parameters
        assert params is not None

        model = params["EnergyModel"]
        type_name = model.get("TypeName")
        if type_name == UsableEnergyLayered.type_name_value():
            value = self.compute_usable_energy_wh()
            if value is not None:
                self.data.unboosted_usable_energy_wh = self.compute_unboosted_usable_energy_wh()

        elif type_name == RequiredEnergyLayered.type_name_value():
            value = self.compute_required_energy_wh()

        else:
            raise RuntimeError(
                f"Unsupported system model {type_name}"
            )

        if value is None:
            return

        self.emit_derived(
            SingleReading(
                ChannelName=dc.Name,
                Value=value,
                ScadaReadTimeUnixMs=int(time.time() * 1000),
            )
        )

    def forecast_in_charge(self) -> HeatingForecast | None:
        """The heating forecast of the actor running the house: local
        control's, with the overestimation, or the house as forecast for the
        leaf ally. None in admin, when neither runs it, and before the first
        forecast."""
        match self.services.prime_actor.auto_state:
            case MainAutoState.LocalControl:
                return self.data.local_control_heating_forecast
            case MainAutoState.LeafTransactiveNode:
                return self.data.heating_forecast
            case _:
                return None

    def handle_near_term_rswt(self, dc: DerivedChannel, payload: SingleReading | None = None) -> None:
        """Once per main-loop pass: emit the RSWT the actor running the house
        judges the buffer against. Nothing is emitted when no actor does, or,
        like usable energy, when the house is not heating."""
        if self.ops.ServiceMode != ServiceMode.Heating:
            return
        forecast = self.forecast_in_charge()
        if forecast is None:
            return
        self.emit_derived(
            SingleReading(
                ChannelName=dc.Name,
                Value=round(near_term_rswt_f(forecast) * 100),
                ScadaReadTimeUnixMs=int(time.time() * 1000),
            )
        )

    def start(self) -> None:
        self.services.add_task(
            asyncio.create_task(self.main(), name="Derived Generator keepalive")
        )

    def stop(self) -> None:
        self._stop_requested = True
        
    async def join(self):
        ...

    @property
    def monitored_names(self) -> Sequence[MonitoredName]:
        return [MonitoredName(self.name, self.MAIN_LOOP_SLEEP_SECONDS * 2.1)]
    
    async def main(self):
        async with aiohttp.ClientSession() as session:
            await self.main_loop(session)

    async def main_loop(self, session: aiohttp.ClientSession) -> None:
        self.log("SynthGen about to get forecasts")
        await self.get_forecasts(session)
        await asyncio.sleep(2)
        while not self._stop_requested:
            self._send(PatInternalWatchdogMessage(src=self.name))

            # Before the forecast, so that the hour that ended is counted
            # with the load forecast made for it, and the new forecast's
            # RSWT repays the deficit as it now is.
            for dc in self.house_deficit_channels:
                self.tick_house_deficit(dc)

            if self.forecast_is_due():
                await self.get_forecasts(session)

            for dc in self.system_models:
                self.handle_system_model(dc)

            for dc in self.near_term_rswt_channels:
                self.handle_near_term_rswt(dc)

            for dc in self.rolling_dist_energy_channels:
                self.tick_rolling_dist_energy(dc)

            await asyncio.sleep(self.MAIN_LOOP_SLEEP_SECONDS)

    def forecast_is_due(self) -> bool:
        """A heating forecast is due when none is held or when the held
        one's first hour is behind the clock."""
        if self.heating_forecast is None:
            return True
        return self.services.clock.now() > self.heating_forecast.Time[0]

    def process_message(self, message: Message) -> Result[bool, BaseException]:
        from_node = self.layout.node(message.Header.Src)
        if not from_node:
            return Ok(True) # or not?
        match message.Payload:
            case SingleReading():
                self.handle_input_reading(from_node, message.Payload)

            case SyncedReadings():
                for ch, val in zip(
                message.Payload.ChannelNameList,
                        message.Payload.ValueList,
                    ):
                    self.handle_input_reading(
                        from_node,
                        SingleReading(
                            ChannelName=ch,
                            Value=val,
                            ScadaReadTimeUnixMs=message.Payload.ScadaReadTimeUnixMs,
                        ),
                    )

            case ChannelReadings():
                for val, ms in zip(
                    message.Payload.ValueList,
                    message.Payload.ScadaReadTimeUnixMsList,
                ):
                    self.handle_input_reading(
                        from_node,
                        SingleReading(
                            ChannelName=message.Payload.ChannelName,
                            Value=val,
                            ScadaReadTimeUnixMs=ms,
                        ),
                    )
        return Ok(True)

    def emit_derived(self, reading: SingleReading) -> None:
        """A derived reading goes to the scada and then, like a device
        reading, to every derived channel that takes it as input."""
        self._send_to(self.primary_scada, reading)
        self._dispatch_derived_input(reading)

    def _dispatch_derived_input(self, payload: SingleReading) -> None:
        derived_channels = self.derived_by_input.get(payload.ChannelName)
        if not derived_channels:
            return

        for dc in derived_channels:
            handler = self.strategy_handlers.get(dc.Strategy)
            if handler is None:
                raise RuntimeError(f"No handler for strategy {dc.Strategy} (dc={dc.Name})")
            handler(dc, payload)

    def handle_input_reading(self, from_node: ShNode, payload: SingleReading) -> None:
        if self.rolling_dist_energy_channels and payload.ChannelName in self._rolling_dist_buffers:
            self._rolling_dist_buffers[payload.ChannelName].append(
                (payload.ScadaReadTimeUnixMs, payload.Value)
            )
        self._dispatch_derived_input(payload)

    def handle_rolling_dist_energy_input(self, dc: DerivedChannel, payload: SingleReading | None = None) -> None:
        """Inputs are accumulated in handle_input_reading; emission is periodic."""

    def handle_house_deficit_input(self, dc: DerivedChannel, payload: SingleReading | None = None) -> None:
        """The deficit reads the distribution energy by minute; emission is periodic."""

    def _deficit_config(self) -> DeficitConfig | None:
        try:
            return DeficitConfig.for_zones(self.ops, self.deficit_zone_names())
        except ValueError as e:
            self.send_warning("house-deficit-config", f"Not tracking the house deficit: {e}")
            return None

    def tick_house_deficit(self, dc: DerivedChannel) -> None:
        """Once per main-loop pass: bring the deficit up to the minute and emit
        it in Wh. It is what the hour started with plus the heat missing since,
        or what the zone temperatures say when that is more, and 0 while the
        zones are satisfied. See house_deficit.py."""
        config = self.deficit_config
        if config is None:
            return
        now_s = self.services.clock.now()
        now_ms = int(now_s * 1000)
        minute_s = int(now_s) // 60 * 60
        hour_s = int(now_s) // 3600 * 3600
        # Up to now: the distribution energy's own tick comes later in the loop.
        self._rolling_dist_integrate_buffers(now_ms)
        hour_ended = False
        if self._deficit_hour_s is None:
            self._deficit_hour_s = hour_s
            self._deficit_hour_start_kwh = self.deficit_kwh
            # The minute under way is only partly measured.
            self._deficit_counted_until_s = minute_s + 60
        elif hour_s > self._deficit_hour_s:
            hour_ended = True
            self._count_missing_heat(hour_s)
            self._deficit_carry_kwh = self._hour_carry_kwh(hour_s - 3600, config)
        else:
            self._count_missing_heat(minute_s)

        deficit = min(config.max_kwh, max(0.0, self._deficit_hour_start_kwh + self._deficit_missing_kwh))
        if should_reset(self.zone_heat_call_fractions(now_ms - RESET_WINDOW_S * 1000, now_ms)):
            if self.deficit_kwh > 0:
                self.log(f"House deficit reset from {round(self.deficit_kwh, 2)} kWh: no zone in heat call")
            deficit = 0.0
            self._deficit_hour_start_kwh = 0.0
            self._deficit_missing_kwh = 0.0
            if hour_ended:
                # The zones took all the heat they wanted: the distribution
                # energy is the load, and the load history takes it as it is.
                self._deficit_carry_kwh = 0.0
        else:
            floor_kwh = zone_floor_kwh(self.zone_below_setpoint_f(), config.k_by_zone(self.deficit_zone_names()))
            deficit = min(config.max_kwh, max(deficit, floor_kwh))

        if hour_ended:
            self.log(
                f"House deficit over the last hour: {round(self._deficit_hour_start_kwh, 2)} -> "
                f"{round(deficit, 2)} kWh (missing heat {round(self._deficit_missing_kwh, 2)} kWh)"
            )
            self._deficit_hour_s = hour_s
            self._deficit_hour_start_kwh = deficit
            self._deficit_missing_kwh = 0.0
            self._count_missing_heat(minute_s)
            self._load_est_kwh_by_hour = {
                h: kwh for h, kwh in self._load_est_kwh_by_hour.items() if h >= hour_s - 3600
            }
        # It moves a little every minute; the file is written per 0.1 kWh.
        if round(deficit, 1) != round(self.deficit_kwh, 1):
            save_deficit(self.deficit_file, deficit, now_s)
        self.deficit_kwh = deficit
        self.emit_derived(
            SingleReading(ChannelName=dc.Name, Value=round(deficit * 1000), ScadaReadTimeUnixMs=now_ms)
        )

    def _count_missing_heat(self, until_s: int) -> None:
        """Add the heat missing over the minutes not yet counted, up to ``until_s``."""
        if until_s <= self._deficit_counted_until_s:
            return
        self._deficit_missing_kwh += missing_heat_kwh(
            self._deficit_counted_until_s,
            until_s,
            self._load_est_kwh_by_hour,
            self._rolling_dist_minute_wh,
            rho(self.ops.HeatingCurve),
        )
        self._deficit_counted_until_s = until_s

    def _hour_carry_kwh(self, hour_start_s: int, config: DeficitConfig) -> float:
        """The deficit's change over the hour starting at ``hour_start_s``, which
        update_load_history adds back to its distribution energy: from the load
        forecast made for it and the distribution energy measured over it, 0
        when either is missing."""
        load_est_kwh = self._load_est_kwh_by_hour.get(hour_start_s)
        dist_wh = self.data.latest_value(HCN.last_hour_dist_energy)
        if load_est_kwh is None or dist_wh is None:
            return 0.0
        start_kwh = self._deficit_hour_start_kwh
        return carried_deficit_kwh(
            start_kwh, load_est_kwh, dist_wh / 1000, rho(self.ops.HeatingCurve), config.max_kwh
        ) - start_kwh

    def deficit_zone_names(self) -> list[str]:
        """The layout's zones in its order, which DeficitKFPerKwhList follows."""
        return [zone.Name for zone in self.layout.hydronic.Zones]

    def zone_heat_call_fractions(self, start_ms: int, end_ms: int) -> dict[str, float | None]:
        """Each zone's share of [start_ms, end_ms] in heat call: the most of
        its circuits'; None when no circuit's history covers the window."""
        fractions: dict[str, float | None] = {}
        for zone in self.layout.hydronic.Zones:
            known: list[float] = []
            for circuit in self.layout.hydronic.ZoneCallCircuits:
                if circuit.ServesZone != zone.Name:
                    continue
                try:
                    channel = self.layout.heat_call_channel(circuit)
                except ValueError:
                    continue
                fraction = self.heat_call_history.fraction(channel, start_ms, end_ms)
                if fraction is not None:
                    known.append(fraction)
            fractions[zone.Name] = max(known) if known else None
        return fractions

    def zone_below_setpoint_f(self) -> dict[str, float]:
        """Each zone's setpoint less its temperature, read on its primary
        circuit; zones missing either are left out."""
        circuits = {c.CircuitPosition: c for c in self.layout.hydronic.ZoneCallCircuits}
        below: dict[str, float] = {}
        for zone in self.layout.hydronic.Zones:
            circuit = circuits[zone.PrimaryCircuitPosition]
            if circuit.TempChannelName is None or circuit.SetpointChannelName is None:
                continue
            temperature = self.channel_temperature(circuit.TempChannelName)
            setpoint = self.channel_temperature(circuit.SetpointChannelName)
            if temperature is not None and setpoint is not None:
                below[zone.Name] = setpoint.f - temperature.f
        return below

    def tick_rolling_dist_energy(self, dc: DerivedChannel) -> None:
        now_ms = int(self.services.clock.now() * 1000)
        self._rolling_dist_integrate_buffers(now_ms)
        value = self._rolling_dist_rolling_hour_wh(self.services.clock.now())
        if value is None:
            self.log("Rolling dist energy: None")
            return
        self.log(f"Rolling dist energy: {value} Wh")
        self.emit_derived(
            SingleReading(
                ChannelName=dc.Name,
                Value=value,
                ScadaReadTimeUnixMs=now_ms,
            )
        )

    def _rolling_dist_minute_start_s(self, unix_s: float) -> int:
        dt = datetime.fromtimestamp(unix_s, self.timezone)
        return int(dt.replace(second=0, microsecond=0).timestamp())

    def _rolling_dist_power_kw(self, held: dict[str, int]) -> float:
        flow = held.get(HCN.dist_flow)
        swt = held.get(HCN.dist_swt)
        rwt = held.get(HCN.dist_rwt)
        if flow is None or flow <= 0 or swt is None or rwt is None:
            return 0.0
        swt_c = self.layout.channel_registry.temperature(HCN.dist_swt, swt).c
        rwt_c = self.layout.channel_registry.temperature(HCN.dist_rwt, rwt).c
        delta_t = swt_c - rwt_c
        if delta_t <= 0:
            return 0.0
        mdot_kg_s = (flow / 100) * self.GALLON_PER_LITER / 60
        return mdot_kg_s * self.WATER_KJ_PER_KG_K * delta_t

    def _rolling_dist_add_wh(self, t0_ms: int, t1_ms: int, power_kw: float) -> None:
        if t1_ms <= t0_ms:
            return
        t = t0_ms
        while t < t1_ms:
            minute_end_ms = (self._rolling_dist_minute_start_s(t / 1000) + 60) * 1000
            seg_end = min(t1_ms, minute_end_ms)
            dt_s = (seg_end - t) / 1000
            minute = self._rolling_dist_minute_start_s(t / 1000)
            self._rolling_dist_minute_wh[minute] = (
                self._rolling_dist_minute_wh.get(minute, 0.0) + power_kw * dt_s / 3.6
            )
            t = seg_end

    def _rolling_dist_integrate_buffers(self, now_ms: int) -> None:
        events: list[tuple[int, str, int]] = []
        for ch, samples in self._rolling_dist_buffers.items():
            for ms, val in samples:
                events.append((ms, ch, val))
        events.sort(key=lambda x: x[0])

        held = {ch: val for ch, (_, val) in self._rolling_dist_last.items()}
        last_ms = {ch: ms for ch, (ms, _) in self._rolling_dist_last.items()}
        t_cursor = self._rolling_dist_integrated_until_ms
        if t_cursor is None and events:
            t_cursor = events[0][0]
        if t_cursor is None:
            for ch in ROLLING_DIST_ENERGY_INPUTS:
                self._rolling_dist_buffers[ch] = []
            return

        for ms, ch, val in events:
            if ms > t_cursor:
                self._rolling_dist_add_wh(t_cursor, ms, self._rolling_dist_power_kw(held))
            held[ch] = val
            last_ms[ch] = ms
            t_cursor = ms

        if now_ms > t_cursor:
            self._rolling_dist_add_wh(t_cursor, now_ms, self._rolling_dist_power_kw(held))

        self._rolling_dist_integrated_until_ms = now_ms
        for ch in ROLLING_DIST_ENERGY_INPUTS:
            self._rolling_dist_buffers[ch] = []
        self._rolling_dist_last = {
            ch: (last_ms[ch], held[ch]) for ch in held
        }

        cutoff = self._rolling_dist_minute_start_s(now_ms / 1000) - (self.ROLLING_DIST_WINDOW_MINUTES * 60)
        for minute in list(self._rolling_dist_minute_wh):
            if minute < cutoff:
                del self._rolling_dist_minute_wh[minute]

    def _rolling_dist_rolling_hour_wh(self, now_s: float) -> int | None:
        end_minute = self._rolling_dist_minute_start_s(now_s)
        total = 0.0
        for i in range(1, self.ROLLING_DIST_WINDOW_MINUTES + 1):
            minute = end_minute - 60 * i
            if minute not in self._rolling_dist_minute_wh:
                return None
            total += self._rolling_dist_minute_wh[minute]
        return int(total)

    # Compute usable and required energy
    def compute_usable_energy_wh(self) -> int | None:
        """The usable energy on local control's heating forecast, the one
        whose load carries the ops word's LoadOverestimationPercent: the
        value of the usable-energy channel. Local control compares it with
        the required energy, which runs on the same forecast."""
        return self.usable_energy_wh(self.data.local_control_heating_forecast)

    def compute_unboosted_usable_energy_wh(self) -> int | None:
        """The usable energy on the house as forecast, without the
        overestimation: what the cold watch reads to judge the stores
        empty."""
        return self.usable_energy_wh(self.data.heating_forecast)

    def usable_energy_wh(self, forecast: HeatingForecast | None) -> int | None:
        """
        Computes the usable thermal energy (Wh) currently stored
        above the return-water temperature `forecast` constrains.

        This method:
        - Simulates layer-by-layer discharge of tanks or buffer
        - Assumes stratified storage
        """
        if self.ops.ServiceMode != ServiceMode.Heating:
            return None

        if not buffer_fresh(self.data, self.layout):
            return None

        if forecast is None:
            self.log("Skipping energy update: heating_forecast not yet available")
            return None

        latest_temps_f = self.data.latest_temperatures_f

        # The vessels the mode discharges: every store tank, or the buffer
        # alone, each GALLONS_PER_TANK.
        ordered_tank_layers = []
        if self.ops.FamilyParams.SeasonalStorageMode== SeasonalStorageMode.AllTanks:
            num_vessels = len(self.layout.store_tanks)
            for tank_idx in sorted(self.layout.store_tanks):
                tank = self.layout.store_tanks[tank_idx]
                ordered_tank_layers.extend([
                    tank.depth1,
                    tank.depth2,
                    tank.depth3,
                ])
        elif self.ops.FamilyParams.SeasonalStorageMode== SeasonalStorageMode.BufferOnly: 
            num_vessels = 1
            ordered_tank_layers = [
                    HCN.buffer.depth1,
                    HCN.buffer.depth2,
                    HCN.buffer.depth3,
                ]
        else:
            raise ValueError(f"Unsupported SeasonalStorageMode {self.ops.FamilyParams.SeasonalStorageMode}")

        simulated_layers_f = [
            latest_temps_f[ch]
            for ch in ordered_tank_layers
            if ch in latest_temps_f
        ]

        if not simulated_layers_f:
            self.log("Usable energy not updated: no buffer/tank temperatures yet")
            return None

        gallons_per_layer = (
            self.GALLONS_PER_TANK * num_vessels
        ) / len(simulated_layers_f)

        mass_kg_per_layer = gallons_per_layer * self.GALLON_PER_LITER

        usable_kwh = 0
        required_swt = self.required_swt_f(forecast)
        while True:
            hottest_f = simulated_layers_f[0]
            rwt_f = self.rwt_f(hottest_f, forecast, required_swt)

            if rwt_f is None:
                return
            if round(hottest_f) == round(rwt_f):
                simulated_layers_f = [
                    sum(simulated_layers_f) / len(simulated_layers_f)
                ] * len(simulated_layers_f)

                if round(simulated_layers_f[0]) == round(rwt_f):
                    break

            delta_c = (hottest_f - rwt_f) * 5 / 9

            # add this layer's delta energy
            usable_kwh += (
                mass_kg_per_layer
                * self.WATER_KWH_PER_KG_K # kWh needed to raise 1 liter 1 deg C
                * delta_c
            )
            # pop the layer
            simulated_layers_f = (
                simulated_layers_f[1:] + [rwt_f]
            )

        # self.log(f"Usable energy: {round(usable_kwh,1)} kWh")
        return int(usable_kwh * 1000)

    def evaluate_strategy(self):
        """
        Send an info Glitch if we think its time to change strategy
        """
        if self.ops.FamilyParams.SeasonalStorageMode != SeasonalStorageMode.BufferOnly:
            return
        if time.time() - self.last_evaluated_strategy > 3600:
            self.last_evaluated_strategy = time.time()
        else:
            return
        # Compared with the required energy, so on the same forecast:
        # local control's.
        forecast = self.data.local_control_heating_forecast
        if forecast is None:
            return
        simulated_layers = [self.ops.HeatingCurve.MaxEwtF]*3
        max_buffer_usable_kwh = 0
        required_swt = self.required_swt_f(forecast)
        while True:
            if round(self.rwt_f(simulated_layers[0], forecast, required_swt)) == round(simulated_layers[0]):
                simulated_layers = [sum(simulated_layers)/len(simulated_layers) for x in simulated_layers]
                if round(self.rwt_f(simulated_layers[0], forecast, required_swt)) == round(simulated_layers[0]):
                    break
            delta_t_celcius = (simulated_layers[0] - self.rwt_f(simulated_layers[0], forecast, required_swt)) * 5/9
            max_buffer_usable_kwh += self.LITERS_PER_LAYER * self.WATER_KWH_PER_KG_K * delta_t_celcius
            simulated_layers = simulated_layers[1:] + [self.rwt_f(simulated_layers[0], forecast, required_swt)]
        self.log(f"Max buffer usable energy: {round(max_buffer_usable_kwh,1)} kWh")
        required_energy_kwh = self.data.latest_value(HCN.required_energy, 0) / 1000
        if round(max_buffer_usable_kwh,1) < round(required_energy_kwh,1):
            summary = "Consider changing strategy to use all tanks and not just the buffer"
            details = f"A full buffer will not have enough energy to go through the next on-peak ({round(max_buffer_usable_kwh,1)}<{round(required_energy_kwh,1)} kWh)"
            self.log(details)
            self.send_info(summary, details)
        
    # How long before an on-peak window opens that the store prepares for
    # it: the off-peak night before a morning window, from the previous
    # evening's window closing. A charging-strategy choice, not a tariff
    # hour.
    PREPARE_HORIZON_H = 11

    def onpeak_windows_ahead(self, now: datetime) -> list[Window]:
        """The on-peak windows the store prepares for: the next OnPeak window
        of the ops word's tariff when it opens within PREPARE_HORIZON_H
        hours, and the window that follows it on the same day, if any. Empty
        when `now` is on-peak or no window is that near."""
        if self.in_onpeak_window(now):
            return []
        first = tou_schedule.next_window(self.ops.Tariff, now, TouPeriod.OnPeak)
        if first is None or first.start - now > timedelta(hours=self.PREPARE_HORIZON_H):
            return []
        second = tou_schedule.next_window(self.ops.Tariff, first.start, TouPeriod.OnPeak)
        if second is not None and second.start.date() == first.start.date():
            return [first, second]
        return [first]

    def hours_in(self, times: Sequence[float], values: Sequence[float], start: datetime, end: datetime) -> list[float]:
        """The values whose forecast hour opens in [start, end)."""
        return [
            v for t, v in zip(times, values)
            if start <= datetime.fromtimestamp(t, tz=self.timezone) < end
        ]

    def compute_required_energy_wh(self) -> int | None:
        """
        Computes the required thermal energy (kWh) needed to cover the
        on-peak windows ahead, based on forecasted load and maximum usable
        storage. Only local control reads it, so it runs on local control's
        heating forecast, the one whose load carries the ops word's
        LoadOverestimationPercent.

        This method:
        - Requires forecasts to be present
        - Does not store state locally

        Returns None until the heating forecast exists. The heating
        forecast is made from the weather forecast, so holding one without
        the other is a defect and raises.

        Which windows lie ahead is asked of the ops word's tariff through
        `onpeak_windows_ahead`. One window ahead needs its forecast energy.
        Two on the same day need the first's energy plus what the second
        needs beyond the recharge the heat pump can do in the gap between
        them, at 80% of its maximum power and the gap's COP (from the gap's
        coldest hour and its highest required supply temperature), capped
        at the store's maximum.
        """
        required_kwh = 0
        time_now = datetime.now(self.timezone)

        if not buffer_fresh(self.data, self.layout):
            return None

        forecast = self.data.local_control_heating_forecast
        if forecast is None:
            self.log("Not updating required energy until forecasts exist")
            return None
        if self.weather_forecast is None:
            raise RuntimeError(
                "Required energy needs the weather forecast, and the generator "
                "holds a heating forecast with no weather forecast behind it"
            )

        def forecast_kwh(start: datetime, end: datetime) -> float:
            return sum(self.hours_in(forecast.Time, forecast.AvgPowerKw, start, end))

        # Find the maximum storage
        if self.ops.FamilyParams.SeasonalStorageMode == SeasonalStorageMode.AllTanks:
            num_layers = len(self.layout.store_tanks) * self.NUM_LAYERS_PER_TANK
        elif self.ops.FamilyParams.SeasonalStorageMode == SeasonalStorageMode.BufferOnly:
            num_layers = self.NUM_LAYERS_PER_TANK # just the buffer
        else:
            raise Exception(f"not prepared for seasonal storage mode {self.ops.FamilyParams.SeasonalStorageMode}")

        simulated_layers = [self.ops.HeatingCurve.MaxEwtF + 10] * num_layers
        max_storage_kwh = 0
        required_swt = self.required_swt_f(forecast)
        while True:
            if round(self.rwt_f(simulated_layers[0], forecast, required_swt)) == round(simulated_layers[0]):
                simulated_layers = [sum(simulated_layers)/len(simulated_layers) for x in simulated_layers]
                if round(self.rwt_f(simulated_layers[0], forecast, required_swt)) == round(simulated_layers[0]):
                    break

            delta_t_celcius = (simulated_layers[0] - self.rwt_f(simulated_layers[0], forecast, required_swt)) * 5/9
            max_storage_kwh += self.LITERS_PER_LAYER * self.WATER_KWH_PER_KG_K * delta_t_celcius
            simulated_layers = simulated_layers[1:] + [self.rwt_f(simulated_layers[0], forecast, required_swt)]
        windows = self.onpeak_windows_ahead(time_now)
        if not windows:
            self.log("Currently in on-peak or no on-peak period coming up soon")
        elif len(windows) == 1:
            [first] = windows
            self.log(f"Preparing for the on-peak window {first.start:%a %H:%M}-{first.end:%H:%M}")
            required_kwh = forecast_kwh(first.start, first.end)
        else:
            first, second = windows
            self.log(
                f"Preparing for the on-peak windows {first.start:%a %H:%M}-{first.end:%H:%M} "
                f"and {second.start:%H:%M}-{second.end:%H:%M}"
            )
            gap_hours = (second.start - first.end).total_seconds() / 3600
            weather = self.weather_forecast.next_hours(FORECAST_HOURS, now_s=time_now.timestamp())
            gap_oat = min(self.hours_in(weather.time, weather.oat_f, first.end, second.start))
            gap_highest_rswt = max(self.hours_in(forecast.Time, forecast.RswtF, first.end, second.start))
            gap_expected_lwt = min(gap_highest_rswt*1.3, self.ops.HeatingCurve.MaxEwtF) # Assume 30% higher water temperature than highest rswt
            gap_cop = self.ops.CopCurve.Intercept + self.ops.CopCurve.LwtMinusOatCoeff*max(0, gap_expected_lwt - gap_oat)
            gap_recharge_kwh = 0.8*gap_hours*self.ops.HpMaxKwEl*gap_cop - forecast_kwh(first.end, second.start) # assume 80% of max power (defrosts, turn on)
            second_missing_kwh = forecast_kwh(second.start, second.end) - gap_recharge_kwh
            required = forecast_kwh(first.start, first.end) + max(0, second_missing_kwh)
            required_kwh = min(required, max_storage_kwh)

        return int(required_kwh * 1000)

    def delta_T(self, swt: float) -> float:
        return delta_t_f(self.ops.HeatingCurve, swt)

    async def get_weather(self, session: aiohttp.ClientSession) -> None:
        self.weather_forecast = await self.services.weather_source.forecast(session)

    async def get_forecasts(self, session: aiohttp.ClientSession):
    
        await self.get_weather(session)
        if self.weather_forecast is None:
            if self.data.heating_forecast is None:
                # No first forecast yet: the loop fetches again next pass.
                self.send_warning(
                    "no-weather-forecast",
                    "The weather source answered with no forecast and no heating forecast is held yet",
                )
            else:
                self.log("No weather forecast available. Could not compute heating forecasts.")
            return
        missing = self.services.weather_source.missing_quantities
        if missing:
            self.send_warning(
                "weather-series-missing",
                f"The forecast on {self.weather_forecast.bundle.Name} has no "
                f"{', '.join(q.value for q in missing)} series; the heating forecast runs on the seasonal template",
            )
        now_s = self.services.clock.now()
        # The hour that last ended goes into the load history. The load
        # forecast steps hour by hour from it, so it is run from the hour
        # now under way; the heating forecast keeps the hours after it.
        hour_end_s = int(now_s) // 3600 * 3600
        self.update_load_history(hour_end_s)
        weather = self.weather_forecast.next_hours(FORECAST_HOURS + 1, hour_end_s - 1)
        t_room_f = self.room_temp_f()
        load_kwh = load_forecast_kwh(
            self.ops.HeatingCurve,
            weather,
            t_room_f,
            self.load_history.dist_kwh,
            self.load_history.oat_f,
        )
        # The load forecast for the hour under way and the next, which the
        # house deficit's missing heat is counted with. A forecast may start
        # at the next hour; the hour under way then keeps the forecast made
        # for it an hour ago.
        for start_s, kwh in zip(weather.time, load_kwh):
            if start_s <= hour_end_s + 3600:
                self._load_est_kwh_by_hour[start_s] = kwh
        ahead = [i for i, t in enumerate(weather.time) if t > now_s][:FORECAST_HOURS]
        times = [weather.time[i] for i in ahead]
        load_kwh = [load_kwh[i] for i in ahead]
        boost = 1 + self.ops.LoadOverestimationPercent / 100

        # The house as forecast goes to the LTN for record-keeping; local
        # control's copy carries the overestimation.
        setpoint_f = self.warmest_zone_setpoint_f()
        repaid_kwh = (
            self.deficit_kwh if self.deficit_config is not None and self.deficit_config.enabled else 0.0
        )
        hf = self.heating_forecast_from(times, load_kwh, setpoint_f, deficit_kwh=repaid_kwh)
        self.data.heating_forecast = hf
        self.data.local_control_heating_forecast = self.heating_forecast_from(
            times, [round(x * boost, 2) for x in load_kwh], setpoint_f
        )
        self.data.first_forecast.set()
        self._send_to(self.ltn, hf)

        if self.system_models and not self.first_required_energy_update_done:
            self.log("Updating usable and required energy")
            self.compute_usable_energy_wh()
            self.compute_required_energy_wh()
            self.first_required_energy_update_done = True

        forecast_start = datetime.fromtimestamp(times[0], tz=self.timezone)
        self.log(
            f"Got a {self.weather_forecast.fidelity_label()} forecast starting "
            f"{forecast_start.strftime('%Y-%m-%d %H:%M:%S')}"
        )

    def heating_forecast_from(
        self, times: list[int], load_kwh: list[float], setpoint_f: float, deficit_kwh: float = 0.0
    ) -> HeatingForecast:
        """The 24-hour heating forecast for a load forecast: the required
        supply temperature and its delta-T for each hour's load. With a house
        deficit, the first hour's RSWT also repays it, at most
        RSWT_RAISE_MAX_F above the load's (house_deficit.raised_rswt_f); the
        power stays the load. The weather word carries no id, so the
        WeatherUid heating.forecast requires is fresh per forecast; the next
        heating.forecast version retires the field."""
        curve = self.ops.HeatingCurve
        required_swt = [round(rswt_f(curve, x, setpoint_f), 2) for x in load_kwh]
        if deficit_kwh > 0 and required_swt:
            required_swt[0] = round(raised_rswt_f(curve, load_kwh[0], deficit_kwh, setpoint_f), 2)
        return HeatingForecast(
            FromGNodeAlias=self.layout.scada_g_node_alias,
            Time=times[:24],
            AvgPowerKw=load_kwh[:24],
            RswtF=required_swt[:24],
            RswtDeltaTF=[round(self.delta_T(x), 2) for x in required_swt][:24],
            WeatherUid=str(uuid.uuid4()),
        )

    def update_load_history(self, hour_end_s: int) -> None:
        """The last four hours of distribution energy and outdoor temperature."""
        # While the house carries a deficit, the distribution energy is less
        # than the house lost; with the deficit enabled, the history takes
        # what it lost (the carry's change added back), so the load forecast
        # does not follow the under-heating down. The carry is 0 when the
        # zones are satisfied: the distribution energy is then the load.
        dist_wh = self.data.latest_value(HCN.last_hour_dist_energy)
        enabled = self.deficit_config is not None and self.deficit_config.enabled
        if dist_wh is not None and enabled and self._deficit_carry_kwh:
            dist_wh = dist_wh + self._deficit_carry_kwh * 1000
        self.load_history.update(hour_end_s, dist_wh, self.weather_forecast)
        self.log(f"Dist energy, last 4 hours (hour, kWh): {self.load_history.dist_kwh}")
        self.log(f"OAT, last 4 hours (hour, °F): {self.load_history.oat_f}")

    def room_temp_f(self) -> float:
        """The warmest of the zones' temperatures, read on each zone's
        primary circuit, or the heating curve's DdRoomTempF."""
        circuits = {c.CircuitPosition: c for c in self.layout.hydronic.ZoneCallCircuits}
        zone_temps_f: list[float] = []
        for zone in self.layout.hydronic.Zones:
            channel = circuits[zone.PrimaryCircuitPosition].TempChannelName
            temperature = None if channel is None else self.channel_temperature(channel)
            if temperature is not None:
                zone_temps_f.append(round(temperature.f, 1))
        t_room_f, note = room_temp_f(zone_temps_f, float(self.ops.HeatingCurve.DdRoomTempF))
        self.log(note)
        return t_room_f

    def warmest_zone_setpoint_f(self) -> float:
        """The warmest of the zones' setpoints, read on each zone's primary
        circuit, or the heating curve's DdRoomTempF."""
        circuits = {c.CircuitPosition: c for c in self.layout.hydronic.ZoneCallCircuits}
        setpoints_f: list[float] = []
        for zone in self.layout.hydronic.Zones:
            channel = circuits[zone.PrimaryCircuitPosition].SetpointChannelName
            setpoint = None if channel is None else self.channel_temperature(channel)
            if setpoint is not None:
                setpoints_f.append(round(setpoint.f, 1))
        return warmest_setpoint_f(setpoints_f, float(self.ops.HeatingCurve.DdRoomTempF))

    def required_swt_f(self, forecast: HeatingForecast | None = None) -> float:
        """The supply temperature the forecast's counted on-peak hours
        require: the bar rwt_f measures a layer against. Reads `forecast`,
        by default the house as forecast (data.heating_forecast); the usable
        and required energy channels pass local control's.

        Which forecast hours count is asked of the ops word's tariff: the
        OnPeak hours in the forecast. Once an OnPeak window has closed
        today and another is still to come, only the hours of the windows
        still to come count, since the night recharges the store before the
        next day's. When no on-peak hour in the forecast counts (going into
        a weekend), the windows' clock hours count on any day.

        One evaluation walks the forecast's hours through the tariff
        schedule, so a layer loop evaluates it once and passes the result to
        each rwt_f call."""
        forecast = self.data.heating_forecast if forecast is None else forecast
        if forecast is None:
            raise RuntimeError(
                "required_swt_f called before heating_forecast is available"
            )
        forecasts_times_tz = [datetime.fromtimestamp(x, tz=self.timezone) for x in forecast.Time]
        timenow = datetime.now(self.timezone)
        ended, remaining = tou_schedule.clock_windows_split(self.ops.Tariff, timenow, TouPeriod.OnPeak)
        later_today_only = bool(ended) and bool(remaining)

        def still_to_come(t: datetime) -> bool:
            hh_mm = tou_schedule.in_tariff_zone(self.ops.Tariff, t).strftime("%H:%M")
            return any(tou_schedule.covers(w, hh_mm) for w in remaining)

        def counted_rswt(in_window: Callable[[datetime], bool]) -> list[float]:
            return [
                rswt for t, rswt in zip(forecasts_times_tz, forecast.RswtF)
                if in_window(t) and (still_to_come(t) or not later_today_only)
            ]

        # Going into a weekend the forecast holds no on-peak hour that
        # counts; the tariff's clock hours then count on any day.
        return max(
            counted_rswt(self.in_onpeak_window) or counted_rswt(self.in_onpeak_clock_hours)
        )

    def rwt_f(
        self,
        swt_f: float,
        forecast: HeatingForecast | None = None,
        required_swt: float | None = None,
    ) -> float:
        """
        Returns the forecast-constrained return water temperature for a given
        source (leaving) water temperature.

        This function models how much heat can be extracted from water at temperature
        `swt_f` while attempting to meet the forecasted load:

        - If `swt_f` is well below the required SWT, no heat can be extracted
        and return temperature equals supply temperature.
        - If `swt_f` is near the required SWT, partial extraction is possible
        with a reduced delta-T.
        - If `swt_f` is above the required SWT, full extraction is assumed.

        NOTE:
        This is not "the return water temperature at required SWT".
        It is a load- and forecast-limited effective return temperature.
        The bar is `required_swt`, by default required_swt_f(`forecast`);
        a caller that measures many layers against one forecast evaluates
        it once and passes it.
        """
        if required_swt is None:
            required_swt = self.required_swt_f(forecast)
        if swt_f < required_swt - 10:
            delta_t = 0
        elif swt_f < required_swt:
            delta_t = self.delta_T(required_swt) * (swt_f-(required_swt-10))/10
        else:
            delta_t = self.delta_T(swt_f)
        return round(swt_f - delta_t,2)
