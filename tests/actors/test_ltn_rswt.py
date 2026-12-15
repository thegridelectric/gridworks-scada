"""The LTN's RSWT for the hour under way: the shared heating-curve model
on the LTN's own load history and room temperature."""

import pytest

from actors.ltn.ltn import Ltn
from heating_curve import LoadHistory, delta_t_f, load_forecast_kwh, rswt_f
from tests.actors.test_flo_request import AVERAGE_ZONE_TEMP_F, WARMEST_SETPOINT_F, live_pair, ops
from tests.actors.test_ltn_flo_exchange import ltn_with_stubs
from weather_source import utc_seconds

HOUR_S = 3600
FORECAST_START_S = utc_seconds("2026-10-18T21:00:00Z")  # the fixture's FirstSliceStart


class PinnedClock:
    def __init__(self, now_s: float) -> None:
        self.now_s = now_s

    def now(self) -> float:
        return self.now_s


def ltn_at(monkeypatch: pytest.MonkeyPatch, now_s: float) -> Ltn:
    ltn, _ = ltn_with_stubs(monkeypatch)
    monkeypatch.setattr(Ltn, "plant_clock", property(lambda self: PinnedClock(now_s)))
    ltn.weather_forecast = live_pair()
    ltn.average_zone_temp_f = AVERAGE_ZONE_TEMP_F
    ltn.warmest_setpoint_f = WARMEST_SETPOINT_F
    ltn.load_history = LoadHistory()
    for hour_end_s in (FORECAST_START_S - HOUR_S, FORECAST_START_S):
        ltn.load_history.update(hour_end_s, 2500, ltn.weather_forecast)
    return ltn


@pytest.mark.asyncio
async def test_the_ltns_rswt_is_the_curves_rswt_for_the_next_hours_load(monkeypatch: pytest.MonkeyPatch) -> None:
    ltn = ltn_at(monkeypatch, FORECAST_START_S - 1)
    curve = ops().HeatingCurve
    weather = ltn.weather_forecast.next_hours(1, FORECAST_START_S - 1)
    load = load_forecast_kwh(
        curve, weather, AVERAGE_ZONE_TEMP_F, ltn.load_history.dist_kwh, ltn.load_history.oat_f
    )[0]
    assert load > 0
    rswt = await ltn.get_RSWT()
    assert rswt == rswt_f(curve, load, WARMEST_SETPOINT_F)


@pytest.mark.asyncio
async def test_minus_delta_t_takes_the_curves_delta_t_at_the_rswt(monkeypatch: pytest.MonkeyPatch) -> None:
    ltn = ltn_at(monkeypatch, FORECAST_START_S - 1)
    curve = ops().HeatingCurve
    rswt = await ltn.get_RSWT()
    assert rswt is not None
    assert await ltn.get_RSWT(minus_deltaT=True) == rswt - delta_t_f(curve, rswt)
    assert delta_t_f(curve, rswt) > 0


@pytest.mark.asyncio
async def test_past_the_forecast_there_is_no_rswt(monkeypatch: pytest.MonkeyPatch) -> None:
    ltn = ltn_at(monkeypatch, FORECAST_START_S + 400 * HOUR_S)
    assert await ltn.get_RSWT() is None
