"""The house's hourly heat load and required source water temperature
(RSWT), from the heating.curve word.

The derived generator and the LTN both forecast the load the same way: the
regression on the curve's AlphaEx6..EtaEx6, fed the last four hours of
distribution energy and outdoor temperature, falling back to the curve's
baseline when there is no history. This module is that forecast and the
history it reads, so neither app keeps a copy of its own.

The load is in heat pump thermal kWh (the distribution meter's kWh scaled
by the curve's RhoTimes100). Any boost for local control's caution, such as
LoadOverestimationPercent, is the caller's to apply on top.

RSWT is the source water temperature at which the distribution, in
constant heat call, delivers the load: the curve's ChcMassFlowKgH times
c_p times the delta-T the curve gives at that temperature,
max(0, ChcDeltaTInterceptF + ChcDeltaTSwtCoeff * SWT), equals the load
divided by rho. It is never below the warmest zone setpoint plus
RSWT_MIN_ABOVE_SETPOINT_F: a radiator needs water well above the room to
deliver heat, and the curve's line is fitted on much hotter water.
"""

from typing import Optional, Sequence

from gwsproto.enums import Quantity
from gwsproto.named_types import HeatingCurve

from weather_source import ForecastPair, HourlyForecast

HISTORY_HOURS = 4
HOUR_S = 3600

WATER_KWH_PER_KG_K = 4.184 / 3600

# The least RSWT, in °F above the warmest zone setpoint.
RSWT_MIN_ABOVE_SETPOINT_F = 20.0

# The average of the zones is believed only inside this range.
ROOM_TEMP_RANGE_F = (40.0, 80.0)

# One finished hour of history: its start in UTC seconds and its value, the
# value None when the hour had no reading. An entry is None when it fell
# more than HISTORY_HOURS behind the latest update.
HistoryEntry = Optional[tuple[int, Optional[float]]]


def baseline_load_kwh(curve: HeatingCurve, weather: HourlyForecast) -> list[float]:
    alpha = curve.BaselineAlphaTimes10 / 10
    beta = curve.BaselineBetaTimes100 / 100
    gamma = curve.BaselineGammaEx6 / 1e6
    return [
        max(0.0, alpha + beta*oat + gamma*ws*(65-oat))
        for oat, ws in zip(weather.oat_f, weather.wind_speed_mph, strict=True)
    ]


def load_forecast_kwh(
    curve: HeatingCurve,
    weather: HourlyForecast,
    t_room_f: float,
    last_four_dist_kwh: Sequence[HistoryEntry],
    last_four_oat_f: Sequence[HistoryEntry],
) -> list[float]:
    """Forecast of the house's hourly heat load from the regression model."""
    dist_kwh: list[float | None] = [None if item is None else item[1] for item in last_four_dist_kwh][-4:]
    oat_f: list[float | None] = [None if item is None else item[1] for item in last_four_oat_f][-4:]

    if not any(value is not None for value in dist_kwh) or not any(value is not None for value in oat_f):
        load = baseline_load_kwh(curve, weather)
    else:
        alpha = curve.AlphaEx6 / 1e6
        beta = curve.BetaEx6 / 1e6
        gamma = curve.GammaEx6 / 1e6
        delta = curve.DeltaEx6 / 1e6
        epsilon = curve.EpsilonEx6 / 1e6
        zeta = curve.ZetaEx6 / 1e6
        eta = curve.EtaEx6 / 1e6
        energy_ratio = curve.RhoTimes100 / 100

        load_window: list[float | None] = [None if value is None else energy_ratio * value for value in dist_kwh]
        oat_window: list[float | None] = oat_f

        load = []
        for oat, ws in zip(weather.oat_f, weather.wind_speed_mph, strict=True):
            deltaT = max(0, t_room_f - oat)
            # Solar irradiance is not in the weather forecast word yet; the
            # delta term is zero until weather.forecast gets a solar field.
            solar_w_m2 = 0
            known_load = [value for value in load_window if value is not None]
            prev_load = known_load[-1]
            prev_load_average_4_hours = sum(known_load) / len(known_load)
            known_oat = [value for value in oat_window if value is not None]
            prev_oat_average_4_hours = sum(known_oat) / len(known_oat) if known_oat else 0.0
            load.append(
                max(
                    0,
                    alpha
                    + beta * deltaT
                    + gamma * ws * deltaT
                    + delta * solar_w_m2
                    + epsilon * prev_oat_average_4_hours
                    + zeta * prev_load
                    + eta * prev_load_average_4_hours
                )
            )
            load_window = [*load_window, load[-1]][-4:]
            oat_window = [*oat_window, oat][-4:]
    return [round(x, 2) for x in load]


def room_temp_f(zone_temps_f: Sequence[float], fallback_f: float) -> tuple[float, str]:
    """The room temperature the load forecast and the RSWT floor read: the
    warmest of the zones' temperatures, or `fallback_f` (the curve's
    DdRoomTempF) when no zone reads or the warmest is outside
    ROOM_TEMP_RANGE_F. With it, a line for the caller's log saying which."""
    if not zone_temps_f:
        return fallback_f, f"No zone temperatures available, setting room temperature to {fallback_f}°F"
    warmest = round(max(zone_temps_f), 1)
    low, high = ROOM_TEMP_RANGE_F
    if warmest < low or warmest > high:
        return fallback_f, f"Warmest zone temperature is out of range ({warmest}°F), setting to {fallback_f}°F"
    return warmest, f"Warmest zone temperature: {warmest}°F"


def warmest_setpoint_f(setpoints_f: Sequence[float], fallback_f: float) -> float:
    """The warmest of the zones' setpoints, or `fallback_f` (the curve's
    DdRoomTempF) when no zone has one."""
    return max(setpoints_f) if setpoints_f else fallback_f


def delta_t_f(curve: HeatingCurve, swt_f: float) -> float:
    """The drop, in °F, from source to return water in constant heat call
    with source water at `swt_f`; zero where the curve's line goes below
    zero."""
    return max(0.0, curve.ChcDeltaTInterceptF + curve.ChcDeltaTSwtCoeff * swt_f)


def rswt_f(curve: HeatingCurve, load_kwh: float, setpoint_f: float) -> float:
    """The required source water temperature, in °F, for an hour's load
    in heat pump thermal kWh: the temperature whose delta_t_f carries the
    load over ChcMassFlowKgH, and never below `setpoint_f` (the warmest
    zone setpoint) plus RSWT_MIN_ABOVE_SETPOINT_F."""
    distribution_kw = max(0.0, load_kwh) / (curve.RhoTimes100 / 100)
    needed_delta_t_f = distribution_kw / (curve.ChcMassFlowKgH * WATER_KWH_PER_KG_K) * 9 / 5
    swt_f = (needed_delta_t_f - curve.ChcDeltaTInterceptF) / curve.ChcDeltaTSwtCoeff
    return max(setpoint_f + RSWT_MIN_ABOVE_SETPOINT_F, swt_f)


class LoadHistory:
    """The last HISTORY_HOURS finished hours of distribution energy (kWh)
    and outdoor temperature (°F) the load forecast reads, oldest first."""

    def __init__(self) -> None:
        self.dist_kwh: list[HistoryEntry] = []
        self.oat_f: list[HistoryEntry] = []

    def update(self, hour_end_s: int, dist_wh: Optional[float], forecast: Optional[ForecastPair]) -> None:
        """Record the hour that ends at `hour_end_s`: its distribution energy
        from the rolling-hour reading `dist_wh` (None when there is none),
        and its outdoor temperature from the forecast slice nearest the hour.
        Without a forecast the temperature history is left as it is.

        The scada and the LTN each keep their own history: the scada records
        the hour at its end from the live channel, the LTN some minutes before
        the slot from its copy of the channel, so the two load forecasts, and
        the RSWTs on them, can differ by a little."""
        hour_start_s = hour_end_s - HOUR_S
        self.dist_kwh = self._recorded(self.dist_kwh, hour_end_s, hour_start_s, None if dist_wh is None else dist_wh / 1000)
        if forecast is None:
            return
        starts = forecast.slice_starts()
        oat_f = forecast.unscaled(Quantity.Temperature)
        hour_oat_f = oat_f[min(range(len(starts)), key=lambda i: abs(starts[i] - hour_start_s))] if starts else None
        self.oat_f = self._recorded(self.oat_f, hour_end_s, hour_start_s, hour_oat_f)

    @staticmethod
    def _recorded(
        history: list[HistoryEntry], hour_end_s: int, hour_start_s: int, value: Optional[float]
    ) -> list[HistoryEntry]:
        """The history with the hour starting at `hour_start_s` set to
        `value`: entries more than HISTORY_HOURS behind `hour_end_s` blanked,
        the hour replaced when it is already the latest, else appended."""
        entry = (hour_start_s, value)
        history = [
            None if item is None or hour_end_s - item[0] > HISTORY_HOURS * HOUR_S else item
            for item in history
        ]
        last = history[-1] if history else None
        if last is not None and last[0] == hour_start_s:
            history[-1] = entry
            return history
        return (history + [entry])[-HISTORY_HOURS:]
