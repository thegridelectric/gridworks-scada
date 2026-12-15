"""The LTN's flo.params is built from the house's facts: the ops word, the
layout's water store, the operating status and a live forecast."""

import json
import logging
from pathlib import Path

import pytest

from actors.ltn.flo_request import (
    MAX_HORIZON_HOURS,
    PRICE_MAX_USD_MWH,
    PRICE_MIN_USD_MWH,
    PriceForecastMissesSlot,
    SeasonalFillForecast,
    StoreState,
    build_flo_params,
    adjust_load_for_buffer,
    load_previous_run,
    next_slot_start_s,
    previous_run_for,
    save_previous_run,
    seconds_to_slot_start,
)
from heating_curve import load_forecast_kwh, rswt_f
from house_deficit import DeficitConfig
from gwsproto.enums import MarketPriceUnit, MarketProductName, MarketQuantityUnit, SeasonalStorageMode, WeatherForecastFidelity
from gwsproto.named_types import (
    FloOptimalPath,
    FloPreviousRun,
    OperationalParams,
    PriceForecast,
    PriceQuantityUnitless,
    WaterStore,
    WeatherForecast,
    WeatherForecastBundleGt,
)
from tests.named_types.weather_fixtures import bundle_dict, forecast_dict
from weather_source import ForecastPair, HourlyForecast, utc_seconds

CONFIG = Path(__file__).resolve().parents[1] / "config"
ALIAS = "d1.isone.ct.newhaven.willow1"
HORIZON = 48
START_S = utc_seconds("2026-10-18T22:00:00Z")
NOW_S = START_S - 1200
STORE = StoreState(top_f=160.0, middle_f=130.0, bottom_f=95.0, thermocline1=2, thermocline2=5, hp_on=False)
AVERAGE_ZONE_TEMP_F = 68.0
WARMEST_SETPOINT_F = 70.0


def price_forecast(hours: int = HORIZON, first_slot_s: int = START_S) -> PriceForecast:
    return PriceForecast(
        FromGNodeAlias="d1.price",
        MarketMakerAlias="d1.isone.ct.newhaven",
        ProductName=MarketProductName.rt60gate5,
        ForecastUid="0b6f4c1e-5a3d-4e9b-8f27-6c1d2e3f4a5b",
        CreatedMs=NOW_S * 1000,
        SlotStartS=[first_slot_s + i * 3600 for i in range(hours)],
        PriceUnit=MarketPriceUnit.USDPerMWh,
        PriceX1000List=[100_000 + 1000 * i for i in range(hours)],
    )


def ops() -> OperationalParams:
    return OperationalParams.model_validate(
        json.loads((CONFIG / "gw.house0.willow.operational.params.json").read_text())
    )


def three_tanks() -> WaterStore:
    return WaterStore(TotalStoreTanks=3, GallonsPerTank=120, TempSensorsPerTank=3)


def live_pair() -> ForecastPair:
    return ForecastPair(
        message=WeatherForecast.model_validate(forecast_dict()),
        bundle=WeatherForecastBundleGt.model_validate(bundle_dict()),
    )


def build(**overrides):
    kwargs = dict(
        ops=ops(),
        water_store=three_tanks(),
        storage_mode=SeasonalStorageMode.AllTanks,
        forecast=live_pair(),
        now_s=NOW_S,
        horizon_hours=HORIZON,
        store=STORE,
        buffer_available_kwh=0.0,
        t_room_f=AVERAGE_ZONE_TEMP_F,
        setpoint_f=WARMEST_SETPOINT_F,
        last_four_dist_kwh=[],
        last_four_oat_f=[],
        g_node_alias=ALIAS,
        start_unix_s=START_S,
        created_ms=NOW_S * 1000,
    )
    kwargs.update(overrides)
    # Not setdefault: from_ops raises on a malformed word, also when a config is passed.
    if "deficit_config" not in kwargs:
        kwargs["deficit_config"] = DeficitConfig.from_ops(kwargs["ops"])
    if "prices" not in kwargs:
        kwargs["prices"] = price_forecast(first_slot_s=kwargs["start_unix_s"])
    return build_flo_params(**kwargs)


def test_the_request_is_the_houses_facts() -> None:
    o = ops()
    pair = live_pair()
    params = build()
    assert params.GNodeAlias == ALIAS
    assert params.StartUnixS == START_S
    assert params.WeatherForecastId == pair.message.ForecastUid
    assert params.TanksModeled == 3
    assert params.GallonsPerTank == 120
    assert params.TempSensorsPerTank == 3
    assert params.HpMaxKwEl == o.HpMaxKwEl
    assert params.HpTurnOnMinutes == o.HpTurnOnMinutes
    assert params.MaxTankTempF == o.HeatingCurve.MaxEwtF
    assert (params.CopIntercept, params.CopLwtMinusOatCoeff) == (
        o.CopCurve.Intercept, o.CopCurve.LwtMinusOatCoeff
    )
    assert params.Tuning == o.FloTuning
    assert (params.PriceMaxUsdMwh, params.PriceMinUsdMwh) == (PRICE_MAX_USD_MWH, PRICE_MIN_USD_MWH)
    assert params.StepDurationMinutes == [60] * HORIZON
    assert params.OatFList == pair.next_hours(HORIZON, NOW_S).oat_f
    assert params.PriceUsdMwhList[0] == 100.0 and params.PriceUsdMwhList[-1] == 100.0 + HORIZON - 1
    assert params.PriceForecastId == price_forecast().ForecastUid
    assert len(params.LoadKwhList) == len(params.RswtFList) == HORIZON
    assert (params.InitialTopTempF, params.InitialThermocline2, params.HpCurrentlyOn) == (160.0, 5, False)
    assert params.PreviousOptimalPath is None and params.PreviousEstimateElecUsdMwhNow is None
    assert params.model_dump(by_alias=True)["TypeName"] == "flo.params"


def test_buffer_only_models_one_tank() -> None:
    params = build(storage_mode=SeasonalStorageMode.BufferOnly, store=STORE._replace(thermocline1=1, thermocline2=2))
    assert params.TanksModeled == 1
    assert params.SeasonalStorageMode is SeasonalStorageMode.BufferOnly


def test_the_horizon_is_the_shortest_of_asked_cap_forecast_and_prices() -> None:
    assert len(build(horizon_hours=96).StepDurationMinutes) == MAX_HORIZON_HOURS
    assert len(build(prices=price_forecast(hours=10)).StepDurationMinutes) == 10
    assert len(build(horizon_hours=6).OatFList) == 6


def test_the_prices_start_at_the_requests_slot() -> None:
    params = build(prices=price_forecast(hours=HORIZON + 2, first_slot_s=START_S - 2 * 3600))
    assert params.PriceUsdMwhList[0] == 102.0
    assert len(params.PriceUsdMwhList) == HORIZON


def test_a_forecast_without_the_requests_slot_is_refused() -> None:
    with pytest.raises(PriceForecastMissesSlot, match="no slot starting at"):
        build(prices=price_forecast(first_slot_s=START_S + 3600))


def test_a_seasonal_fill_is_refused() -> None:
    pair = live_pair()
    pair.message.SeriesList[0].Fidelity = WeatherForecastFidelity.SeasonalTemplate
    with pytest.raises(SeasonalFillForecast, match="Temperature"):
        build(forecast=pair)


def test_the_buffers_energy_comes_off_the_first_hours() -> None:
    curve = ops().HeatingCurve  # 5.5 - 0.10 * oat
    weather = HourlyForecast(time=[1, 2, 3], oat_f=[30.0, 30.0, 30.0], wind_speed_mph=[0.0, 0.0, 0.0])
    empty: list[tuple[int, float | None] | None] = []
    base = load_forecast_kwh(curve, weather, AVERAGE_ZONE_TEMP_F, empty, empty)
    assert base == [2.5, 2.5, 2.5]
    assert adjust_load_for_buffer(base, 0.0) == [2.5, 2.5, 2.5]
    assert adjust_load_for_buffer(base, 3.0) == [0.0, 2.0, 2.5]
    assert adjust_load_for_buffer(base, -1.0) == [3.5, 2.5, 2.5]


def test_the_rswt_list_is_the_curves_rswt_for_each_hours_load() -> None:
    params = build()
    curve = ops().HeatingCurve
    assert params.RswtFList == [
        round(rswt_f(curve, x, WARMEST_SETPOINT_F), 2) for x in params.LoadKwhList
    ]


def previous_run() -> FloPreviousRun:
    """A run from the slot before START_S that cleared at 3 kW."""
    return FloPreviousRun(
        Path=FloOptimalPath(StartUnixS=START_S - 3600, StepDurationMinutes=[60, 60], HpAvgWList=[3000, 0], StoreWhList=[20000, 18000]),
        ClearedPairIndex=1,
        ClearedPair=PriceQuantityUnitless(PriceX1000=150000, QuantityX1000=3000),
        PriceUnit=MarketPriceUnit.USDPerMWh,
        QuantityUnit=MarketQuantityUnit.AvgkW,
        NextSlotPriceX1000=101500,
        CreatedMs=(START_S - 3540) * 1000,
    )


def test_a_previous_run_is_handed_on_in_the_requests_units() -> None:
    run = previous_run()
    params = build(previous=run)
    assert params.PreviousOptimalPath == run.Path
    assert params.PreviousEstimateElecUsdMwhNow == 101.5


def test_a_previous_run_is_only_for_the_slot_its_first_step_ends_at() -> None:
    run = previous_run()
    assert previous_run_for(run, START_S) == run
    assert previous_run_for(run, START_S + 3600) is None
    assert previous_run_for(None, START_S) is None


def test_a_previous_run_survives_the_disk_as_its_word(tmp_path: Path) -> None:
    run = previous_run()
    file = tmp_path / "previous_run.json"
    assert load_previous_run(file) is None
    save_previous_run(file, run)
    assert FloPreviousRun.model_validate_json(file.read_text()).TypeName == "flo.previous.run"
    assert load_previous_run(file) == run


def test_a_previous_run_the_loader_cannot_read_is_logged_and_dropped(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """A file from before the word's current shape, or no JSON at all, is a
    warning naming the file, and the LTN starts with no previous run."""
    file = tmp_path / "previous_run.json"
    stale = previous_run().model_dump(by_alias=True)
    del stale["ClearedPair"]
    stale["ClearedPriceX1000"] = 150000
    file.write_text(json.dumps(stale))
    with caplog.at_level(logging.WARNING):
        assert load_previous_run(file) is None
    assert str(file) in caplog.text
    file.write_text("not json")
    assert load_previous_run(file) is None


def test_the_next_slot_is_the_next_whole_hour_of_the_epoch() -> None:
    assert next_slot_start_s(START_S - 180) == START_S
    assert next_slot_start_s(START_S) == START_S + 3600
    assert seconds_to_slot_start(START_S - 180) == 180
    assert seconds_to_slot_start(START_S) == 3600
    assert seconds_to_slot_start(START_S - 0.5) == 1


def test_the_slot_does_not_move_at_a_clock_change() -> None:
    """At 01:57 EDT on 2026-11-01 the next hour on the wall is 01:00 EST,
    one slot later in the epoch; a local-time hour would name 02:00 EST
    (07:00Z) and the bid would miss the price. Spring forward the same."""
    assert next_slot_start_s(utc_seconds("2026-11-01T05:57:00Z")) == utc_seconds("2026-11-01T06:00:00Z")
    assert next_slot_start_s(utc_seconds("2026-03-08T06:57:00Z")) == utc_seconds("2026-03-08T07:00:00Z")


def ops_with(**experimental: object) -> OperationalParams:
    data = json.loads((CONFIG / "gw.house0.willow.operational.params.json").read_text())
    data["FloTuning"]["Experimental"].update(experimental)
    return OperationalParams.model_validate(data)


def test_an_untracked_deficit_leaves_the_tuning_alone() -> None:
    o = ops_with()
    assert build(ops=o, deficit_kwh=2.0).Tuning == o.FloTuning


def test_a_tracked_but_not_enabled_deficit_hands_the_flo_the_curve_but_stays_off() -> None:
    """Shadow mode: the FLO ignores the deficit without DeficitEnabled, but the
    request carries what a re-run needs to turn it on."""
    o = ops_with(DeficitMaxKwh=4.0, DeficitKFPerKwhList=[0.5])
    experimental = build(ops=o, deficit_kwh=2.0).Tuning.Experimental
    assert "DeficitEnabled" not in experimental
    assert experimental["Rho"] == o.HeatingCurve.RhoTimes100 / 100
    assert experimental["ChcMassFlowKgH"] == float(o.HeatingCurve.ChcMassFlowKgH)
    assert experimental["InitialDeficitKwh"] == 2.0
    off = build(ops=ops_with(DeficitEnabled=False, DeficitMaxKwh=4.0, DeficitKFPerKwhList=[0.5])).Tuning.Experimental
    assert off["DeficitEnabled"] is False and "Rho" in off


def test_an_enabled_deficit_hands_the_flo_the_curve_rho_and_the_deficit() -> None:
    o = ops_with(DeficitEnabled=True, DeficitMaxKwh=4.0, DeficitKFPerKwhList=[0.5])
    curve = o.HeatingCurve
    experimental = build(ops=o, deficit_kwh=2.3456).Tuning.Experimental
    assert experimental["DeficitEnabled"] is True and experimental["DeficitMaxKwh"] == 4.0
    assert experimental["ChcDeltaTInterceptF"] == curve.ChcDeltaTInterceptF
    assert experimental["ChcDeltaTSwtCoeff"] == curve.ChcDeltaTSwtCoeff
    assert experimental["ChcMassFlowKgH"] == float(curve.ChcMassFlowKgH)
    assert experimental["Rho"] == curve.RhoTimes100 / 100
    assert experimental["InitialDeficitKwh"] == 2.346
    assert experimental["DeficitKFPerKwhList"] == [0.5]
    # The ops word itself is not changed, and an unknown deficit is none.
    assert "Rho" not in o.FloTuning.Experimental
    assert build(ops=o).Tuning.Experimental["InitialDeficitKwh"] == 0.0


def test_an_enabled_deficit_the_scada_does_not_track_is_handed_on_as_disabled() -> None:
    for o in (
        ops_with(DeficitEnabled=True),
        ops_with(DeficitEnabled=True, DeficitMaxKwh=-1.0, DeficitKFPerKwhList=[0.5]),
        # Two k for willow's one zone.
        ops_with(DeficitEnabled=True, DeficitMaxKwh=4.0, DeficitKFPerKwhList=[0.5, 0.5]),
    ):
        experimental = build(ops=o, deficit_config=None, deficit_kwh=2.0).Tuning.Experimental
        assert experimental["DeficitEnabled"] is False and "Rho" not in experimental
