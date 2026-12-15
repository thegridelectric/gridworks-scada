"""The LTN's request to its FLO: one flo.params built from the house's
facts (the ops word, the layout's water store, the operating status, the
forecast and the store's measured state)."""

import logging
from pathlib import Path
from typing import NamedTuple, Optional, Sequence, Union

from gwsproto.enums import SeasonalStorageMode, WeatherForecastFidelity
from gwsproto.named_types import (
    FloParams,
    FloPreviousRun,
    FloTuningAlice,
    FloTuningBruce,
    OperationalParams,
    PriceForecast,
    WaterStore,
)
from actors.ltn.market import MARKET_SLOT_S
from heating_curve import HistoryEntry, load_forecast_kwh, rswt_f
from house_deficit import DeficitConfig
from weather_source import FORECAST_HOURS, ForecastPair, HourlyForecast

MODULE_LOGGER = logging.getLogger(__name__)

MAX_HORIZON_HOURS = 48
STEP_MINUTES = 60

# The market's price bounds. No word states them yet; the MarketMaker's
# product word retires these two constants.
PRICE_MAX_USD_MWH = 2000.0
PRICE_MIN_USD_MWH = -100.0

class SeasonalFillForecast(ValueError):
    """The forecast pair is a seasonal fill, so the LTN runs no FLO on it."""


class PriceForecastMissesSlot(ValueError):
    """The price forecast has no slot starting when the request does, so the
    LTN runs no FLO on it."""


def price_usd_mwh_from(prices: PriceForecast, start_unix_s: int) -> list[float]:
    """The forecast's prices in USD/MWh from the slot that starts at
    `start_unix_s` to the forecast's end, one per hourly step."""
    if start_unix_s not in prices.SlotStartS:
        raise PriceForecastMissesSlot(
            f"Price forecast {prices.ForecastUid} has no slot starting at {start_unix_s}; "
            f"its slots run {prices.SlotStartS[0]} to {prices.SlotStartS[-1]}."
        )
    first = prices.SlotStartS.index(start_unix_s)
    return [x / 1000 for x in prices.PriceX1000List[first:]]


class StoreState(NamedTuple):
    """The store as measured when the request is built: the three-layer
    temperatures, the thermoclines as sensor-layer counts from the top,
    and whether the heat pump is running."""

    top_f: float
    middle_f: float
    bottom_f: float
    thermocline1: int
    thermocline2: int
    hp_on: bool


def previous_run_ends_at(run: FloPreviousRun) -> int:
    """When the run's path's first step ends: the start of the slot the run
    is the previous run for."""
    return run.Path.StartUnixS + run.Path.StepDurationMinutes[0] * 60


def previous_run_for(run: Optional[FloPreviousRun], start_unix_s: int) -> Optional[FloPreviousRun]:
    """The run when its first step ends at `start_unix_s`, else nothing: a
    run from any other slot is no previous run for this one."""
    if run is None or previous_run_ends_at(run) != start_unix_s:
        return None
    return run


def previous_price_usd_mwh(run: FloPreviousRun) -> float:
    """The run's next-slot price as the request states it: USD per MWh."""
    return run.NextSlotPriceX1000 / 1000


def save_previous_run(file: Path, run: FloPreviousRun) -> None:
    """The run on disk as its word."""
    file.write_text(run.model_dump_json(by_alias=True))


def load_previous_run(file: Path) -> Optional[FloPreviousRun]:
    """The run saved by `save_previous_run`, or nothing when there is none
    or the file is not a `flo.previous.run` the LTN can read, which is a
    warning naming the file: the LTN then starts without a previous run."""
    if not file.exists():
        return None
    try:
        return FloPreviousRun.model_validate_json(file.read_text())
    except ValueError as e:
        MODULE_LOGGER.warning("Ignoring %s, not a flo.previous.run this LTN reads: %s", file, e)
        return None


def next_slot_start_s(now_s: float) -> int:
    """The start of the market slot after the one `now_s` is in, in UTC
    seconds: whole slots of the epoch, so a clock change in the plant's
    timezone does not move it."""
    return (int(now_s) // MARKET_SLOT_S + 1) * MARKET_SLOT_S


def seconds_to_slot_start(now_s: float) -> int:
    """Whole seconds from `now_s` to the start of the next market slot."""
    return next_slot_start_s(now_s) - int(now_s)


def live_forecast(forecast: ForecastPair) -> ForecastPair:
    """The pair itself when every series is live or stored; a seasonal
    fill is refused."""
    filled = [s.Quantity.value for s in forecast.message.SeriesList if s.Fidelity is WeatherForecastFidelity.SeasonalTemplate]
    if filled:
        raise SeasonalFillForecast(
            f"Forecast {forecast.message.ForecastUid} on {forecast.message.BundleName} "
            f"is a seasonal fill ({', '.join(filled)})"
        )
    return forecast


def adjust_load_for_buffer(load_kwh: list[float], buffer_available_kwh: float) -> list[float]:
    """Add/remove load from the first hours to account for the buffer's current energy."""
    load = list(load_kwh)
    remaining = buffer_available_kwh
    if remaining < 0:
        load[0] += -remaining
    else:
        i = 0
        while remaining > 0 and i < len(load):
            taken = min(remaining, load[i])
            load[i] -= taken
            remaining -= taken
            i += 1
    return [round(x, 2) for x in load]


def flo_tuning(
    ops: OperationalParams, deficit_config: Optional[DeficitConfig], deficit_kwh: Optional[float]
) -> Union[FloTuningAlice, FloTuningBruce]:
    """The ops word's FLO tuning, and when the scada tracks the house deficit
    (``deficit_config``, DeficitConfig.for_zones of the word), what the
    FLO's house deficit needs added there: the heating curve's constant heat
    call regression and rho, so that the FLO models the same curve as the
    RSWTs it is sent, and the initial deficit (0 when it is not known). They
    are sent in shadow mode too (DeficitEnabled absent or false): the FLO
    reads them only with DeficitEnabled, and a re-run of the request can
    then turn the deficit on. DeficitEnabled without a ``deficit_config``
    (no, or a malformed, DeficitMaxKwh or DeficitKFPerKwhList, or not one k
    per zone) is handed on as false: the scada does not track the deficit
    then."""
    tuning = ops.FloTuning
    experimental = getattr(tuning, "Experimental", None)
    if not experimental:
        return tuning
    if deficit_config is None:
        if experimental.get("DeficitEnabled") is not True:
            return tuning
        return tuning.model_copy(update={"Experimental": {**experimental, "DeficitEnabled": False}})
    curve = ops.HeatingCurve
    return tuning.model_copy(
        update={
            "Experimental": {
                **experimental,
                "ChcDeltaTInterceptF": curve.ChcDeltaTInterceptF,
                "ChcDeltaTSwtCoeff": curve.ChcDeltaTSwtCoeff,
                "ChcMassFlowKgH": float(curve.ChcMassFlowKgH),
                "Rho": curve.RhoTimes100 / 100,
                "InitialDeficitKwh": round(deficit_kwh or 0.0, 3),
            }
        }
    )


def build_flo_params(
    *,
    ops: OperationalParams,
    water_store: WaterStore,
    storage_mode: SeasonalStorageMode,
    forecast: ForecastPair,
    now_s: float,
    horizon_hours: int,
    prices: PriceForecast,
    store: StoreState,
    buffer_available_kwh: float,
    t_room_f: float,
    setpoint_f: float,
    last_four_dist_kwh: Sequence[HistoryEntry],
    last_four_oat_f: Sequence[HistoryEntry],
    g_node_alias: str,
    start_unix_s: int,
    created_ms: int,
    previous: Optional[FloPreviousRun] = None,
    deficit_config: Optional[DeficitConfig] = None,
    deficit_kwh: Optional[float] = None,
) -> FloParams:
    """The request for one run: the horizon is the shortest of what was
    asked, the cap, the forecast and the prices; the store modeled is the
    whole store in AllTanks and one tank in BufferOnly. ``deficit_config``
    and ``deficit_kwh``, the house deficit, are for the tuning (flo_tuning)."""
    weather = live_forecast(forecast).next_hours(FORECAST_HOURS, now_s)
    price_usd_mwh = price_usd_mwh_from(prices, start_unix_s)
    horizon = min(horizon_hours, MAX_HORIZON_HOURS, len(weather.time), len(price_usd_mwh))
    weather = HourlyForecast(
        time=weather.time[:horizon],
        oat_f=weather.oat_f[:horizon],
        wind_speed_mph=weather.wind_speed_mph[:horizon],
    )
    load = load_forecast_kwh(ops.HeatingCurve, weather, t_room_f, last_four_dist_kwh, last_four_oat_f)
    load_adjusted = adjust_load_for_buffer(load, buffer_available_kwh)
    rswt = [round(rswt_f(ops.HeatingCurve, x, setpoint_f), 2) for x in load]
    tanks_modeled = water_store.TotalStoreTanks if storage_mode is SeasonalStorageMode.AllTanks else 1
    return FloParams(
        GNodeAlias=g_node_alias,
        CreatedMs=created_ms,
        StartUnixS=start_unix_s,
        StepDurationMinutes=[STEP_MINUTES] * horizon,
        PriceUsdMwhList=price_usd_mwh[:horizon],
        OatFList=[float(t) for t in weather.oat_f],
        LoadKwhList=load_adjusted,
        RswtFList=rswt,
        WeatherForecastId=forecast.message.ForecastUid,
        PriceForecastId=prices.ForecastUid,
        SeasonalStorageMode=storage_mode,
        TanksModeled=tanks_modeled,
        GallonsPerTank=water_store.GallonsPerTank,
        TempSensorsPerTank=water_store.TempSensorsPerTank,
        MaxTankTempF=float(ops.HeatingCurve.MaxEwtF),
        InitialTopTempF=float(store.top_f),
        InitialMiddleTempF=float(store.middle_f),
        InitialBottomTempF=float(store.bottom_f),
        InitialThermocline1=store.thermocline1,
        InitialThermocline2=store.thermocline2,
        HpCurrentlyOn=store.hp_on,
        HpMaxKwEl=ops.HpMaxKwEl,
        HpTurnOnMinutes=ops.HpTurnOnMinutes,
        CopIntercept=ops.CopCurve.Intercept,
        CopLwtMinusOatCoeff=ops.CopCurve.LwtMinusOatCoeff,
        PriceMaxUsdMwh=PRICE_MAX_USD_MWH,
        PriceMinUsdMwh=PRICE_MIN_USD_MWH,
        PreviousOptimalPath=previous.Path if previous else None,
        PreviousEstimateElecUsdMwhNow=previous_price_usd_mwh(previous) if previous else None,
        Tuning=flo_tuning(ops, deficit_config, deficit_kwh),
    )
