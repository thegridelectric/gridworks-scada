"""The load forecast and RSWT the scada and the LTN share: the four-hour
histories the load reads, the room temperature, the two load forecast
functions, and the constant-heat-call delta-T and RSWT."""

from heating_curve import (
    RSWT_MIN_ABOVE_SETPOINT_F,
    WATER_KWH_PER_KG_K,
    LoadHistory,
    baseline_load_kwh,
    delta_t_f,
    load_forecast_kwh,
    room_temp_f,
    rswt_f,
)
from tests.actors.test_flo_request import AVERAGE_ZONE_TEMP_F, live_pair, ops
from weather_source import HourlyForecast, utc_seconds

HOUR_S = 3600
FORECAST_START_S = utc_seconds("2026-10-18T21:00:00Z")  # the fixture's FirstSliceStart


def test_four_consecutive_hours_keep_four_hours_of_dist_energy() -> None:
    history = LoadHistory()
    hour_ends = [FORECAST_START_S + i * HOUR_S for i in range(1, 5)]
    for hour_end_s in hour_ends:
        history.update(hour_end_s, 2500, live_pair())
    assert history.dist_kwh == [(s - HOUR_S, 2.5) for s in hour_ends]


def test_a_fifth_hour_drops_the_oldest() -> None:
    history = LoadHistory()
    hour_ends = [FORECAST_START_S + i * HOUR_S for i in range(1, 6)]
    for hour_end_s in hour_ends:
        history.update(hour_end_s, 2500, live_pair())
    assert [item[0] for item in history.dist_kwh if item] == [s - HOUR_S for s in hour_ends[1:]]


def test_the_same_hour_twice_is_one_entry_with_the_latest_reading() -> None:
    history = LoadHistory()
    history.update(FORECAST_START_S, 2500, live_pair())
    history.update(FORECAST_START_S, 3000, live_pair())
    assert history.dist_kwh == [(FORECAST_START_S - HOUR_S, 3.0)]


def test_an_hour_more_than_four_behind_is_blanked() -> None:
    history = LoadHistory()
    history.update(FORECAST_START_S, 2500, live_pair())
    history.update(FORECAST_START_S + 6 * HOUR_S, 2000, live_pair())
    assert history.dist_kwh == [None, (FORECAST_START_S + 5 * HOUR_S, 2.0)]


def test_no_reading_is_an_hour_without_a_value() -> None:
    history = LoadHistory()
    history.update(FORECAST_START_S, None, live_pair())
    assert history.dist_kwh == [(FORECAST_START_S - HOUR_S, None)]


def test_oat_history_fills_when_the_forecast_starts_at_the_hour_end() -> None:
    """The finished hour is before the forecast's first slice; the nearest
    slice stands in for it rather than leaving the hour empty."""
    history = LoadHistory()
    pair = live_pair()
    history.update(FORECAST_START_S, 2500, pair)
    first_slice_oat_f = pair.next_hours(1, FORECAST_START_S - 1).oat_f[0]
    assert history.oat_f == [(FORECAST_START_S - HOUR_S, first_slice_oat_f)]


def test_without_a_forecast_only_the_dist_energy_is_recorded() -> None:
    history = LoadHistory()
    history.update(FORECAST_START_S, 2500, None)
    assert history.dist_kwh == [(FORECAST_START_S - HOUR_S, 2.5)]
    assert history.oat_f == []


def test_a_full_history_leaves_the_baseline_model() -> None:
    curve = ops().HeatingCurve
    weather = HourlyForecast(
        time=[1, 2, 3], oat_f=[30.0, 30.0, 30.0], wind_speed_mph=[0.0, 0.0, 0.0]
    )
    history = [(i * HOUR_S, 2.0) for i in range(4)]
    oats = [(i * HOUR_S, 30.0) for i in range(4)]
    regression = load_forecast_kwh(curve, weather, AVERAGE_ZONE_TEMP_F, history, oats)
    assert regression != baseline_load_kwh(curve, weather)
    assert all(load >= 0 for load in regression)
    empty: list[tuple[int, float | None] | None] = []
    assert load_forecast_kwh(
        curve, weather, AVERAGE_ZONE_TEMP_F, empty, empty
    ) == baseline_load_kwh(curve, weather)


def test_the_room_temperature_is_the_warmest_zone() -> None:
    t_room_f, _ = room_temp_f([66.0, 69.0], 62.0)
    assert t_room_f == 69.0


def test_no_zone_or_an_implausible_average_falls_back() -> None:
    assert room_temp_f([], 62.0)[0] == 62.0
    assert room_temp_f([30.0, 35.0], 62.0)[0] == 62.0
    assert room_temp_f([85.0], 62.0)[0] == 62.0


def test_delta_t_is_the_curves_line_and_never_negative() -> None:
    curve = ops().HeatingCurve  # -24.56 + 0.305 * SWT
    assert abs(delta_t_f(curve, 150.0) - (-24.56 + 0.305 * 150.0)) < 1e-9
    assert delta_t_f(curve, 70.0) == 0.0


def test_the_rswt_carries_the_load_over_the_constant_heat_call_flow() -> None:
    curve = ops().HeatingCurve
    rho = curve.RhoTimes100 / 100
    for load_kwh in (1.0, 4.0, 10.0):
        swt = rswt_f(curve, load_kwh, AVERAGE_ZONE_TEMP_F)
        delivered_kw = curve.ChcMassFlowKgH * WATER_KWH_PER_KG_K * delta_t_f(curve, swt) * 5 / 9
        assert abs(delivered_kw - load_kwh / rho) < 1e-9


def test_the_rswt_rises_with_the_load() -> None:
    curve = ops().HeatingCurve
    rswts = [rswt_f(curve, x, AVERAGE_ZONE_TEMP_F) for x in (0.0, 2.0, 4.0, 8.0)]
    assert rswts == sorted(rswts) and len(set(rswts)) == 4


def test_with_no_load_the_rswt_is_where_delta_t_reaches_zero() -> None:
    curve = ops().HeatingCurve
    zero_delta_t_swt = -curve.ChcDeltaTInterceptF / curve.ChcDeltaTSwtCoeff
    cool_setpoint_f = zero_delta_t_swt - RSWT_MIN_ABOVE_SETPOINT_F - 5
    assert abs(rswt_f(curve, 0.0, cool_setpoint_f) - zero_delta_t_swt) < 1e-9


def test_the_rswt_is_never_within_the_margin_of_the_setpoint() -> None:
    curve = ops().HeatingCurve
    warm_setpoint_f = -curve.ChcDeltaTInterceptF / curve.ChcDeltaTSwtCoeff
    assert rswt_f(curve, 0.0, warm_setpoint_f) == warm_setpoint_f + RSWT_MIN_ABOVE_SETPOINT_F
