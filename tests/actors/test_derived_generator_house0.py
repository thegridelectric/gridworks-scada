"""derived-generator on the sim House0 fixture: one pass of its main loop
after the first forecasts, the pass that computes usable energy from the
tank temperatures and required energy from the forecasts. Guards the
partition residue where the actor lost its temperature read a minute into
every boot and its watchdog stopped the scada. The required-energy pass
runs at every hour of every weekday on a pinned clock, since which branch
it takes depends on the hour and the day."""

import asyncio
import datetime
import json
import time
import uuid
from pathlib import Path

import aiohttp
import pytest

from actors import LeafAlly, derived_generator
from actors.derived_generator import DerivedGenerator
from actors.hydronic.cold import ColdWatch
from actors.hydronic.shared import dispatch_channels
from actors.local_control_loader import LocalControl
from gwsproto.named_types import DispatchHold, HeatingForecast, OperationalParams, SingleReading, WeatherSeasonalTemplateGt
from gwsproto.names.core.node_names import CoreNodeNames
from gwsproto.names.hydronic_spaceheat.channel_names import HydronicSpaceheatChannelNames as HCN
from scada_app import ScadaApp
from clock import ManualClock
from gwsproto.enums import LocalControlTopState, LogLevel, MainAutoState, Quantity, SeasonalStorageMode, ServiceMode
from gwsproto.named_types import Glitch
from weather_source import ForecastPair, SimWeatherSource, WeatherSourceKind, seasonal_fill, sim_forecast
from tests.utils.channel_data import set_latest_read_time

CONFIG = Path(__file__).parent.parent / "config"


@pytest.fixture(params=["orange", "willow"])
def app(request: pytest.FixtureRequest) -> ScadaApp:
    settings = ScadaApp.get_settings()
    settings.paths.hardware_layout = CONFIG / f"gw.house0.{request.param}.layout.json"
    settings.paths.operational_params = CONFIG / f"gw.house0.{request.param}.operational.params.json"
    settings.paths.mkdirs()
    scada_app = ScadaApp(app_settings=settings)
    scada_app.instantiate()
    return scada_app


@pytest.fixture
def hazel_app() -> ScadaApp:
    """The sieg-less House0 hazel app: the layout with a secondary pump."""
    settings = ScadaApp.get_settings()
    settings.paths.hardware_layout = CONFIG / "gw.house0.no.sieg.hazel.layout.json"
    settings.paths.operational_params = CONFIG / "gw.house0.no.sieg.hazel.operational.params.json"
    settings.paths.mkdirs()
    scada_app = ScadaApp(app_settings=settings)
    scada_app.instantiate()
    return scada_app


@pytest.fixture
def sim_weather_app() -> ScadaApp:
    """The willow app on the simulated weather source."""
    settings = ScadaApp.get_settings()
    settings.paths.hardware_layout = CONFIG / "gw.house0.willow.layout.json"
    settings.paths.operational_params = CONFIG / "gw.house0.willow.operational.params.json"
    settings.paths.mkdirs()
    settings.weather_source = WeatherSourceKind.Sim
    scada_app = ScadaApp(app_settings=settings)
    scada_app.instantiate()
    return scada_app


@pytest.fixture
def clocked_app() -> tuple[ScadaApp, ManualClock]:
    """The willow app on a manual clock the test moves."""
    settings = ScadaApp.get_settings()
    settings.paths.hardware_layout = CONFIG / "gw.house0.willow.layout.json"
    settings.paths.operational_params = CONFIG / "gw.house0.willow.operational.params.json"
    settings.paths.mkdirs()
    clock = ManualClock(start_s=1_767_625_200)  # 2026-01-05 10:00 EST
    scada_app = ScadaApp(app_settings=settings, clock=clock)
    scada_app.instantiate()
    return scada_app, clock


def forecast_hours(now_s: float) -> list[int]:
    """Hourly for 48 h from the hour after now_s."""
    top = int(now_s) // 3600 * 3600 + 3600
    return [top + 3600 * i for i in range(48)]


def a_weather_forecast(actor: DerivedGenerator, now_s: float | None = None) -> ForecastPair:
    """The weather forecast the generator holds whenever it holds a heating
    forecast: the simulated bundle from the next hour, a steady 30 F and no wind."""
    now_s = time.time() if now_s is None else now_s
    return sim_forecast(now_s, oat_f=30.0, wind_speed_mph=0.0)


def a_day_of_forecast(actor: DerivedGenerator, now_s: float | None = None) -> HeatingForecast:
    """Hourly for 48 h from the next hour: a mild load, a required supply
    temperature below hot tanks, so extraction is possible."""
    now_s = time.time() if now_s is None else now_s
    times = forecast_hours(now_s)
    return HeatingForecast(
        FromGNodeAlias=actor.layout.scada_g_node_alias,
        Time=times,
        AvgPowerKw=[3.0] * 48,
        RswtF=[120.0] * 48,
        RswtDeltaTF=[20.0] * 48,
        WeatherUid=str(uuid.uuid4()),
        ForecastCreatedS=int(now_s),
    )


def hold_forecast(actor: DerivedGenerator, forecast: HeatingForecast) -> None:
    """`forecast` as both heating forecasts the generator holds: the house
    as forecast and local control's, for tests the overestimation does not
    concern."""
    actor.data.heating_forecast = forecast
    actor.data.local_control_heating_forecast = forecast


def hot_tanks(actor: DerivedGenerator) -> None:
    """Every store and buffer layer at 150 F, the buffer read just now."""
    data = actor.data
    stamp = int(time.time() * 1000)
    for ch in dispatch_channels(actor.layout):
        set_latest_read_time(data, ch, stamp)
    for tank in actor.layout.store_tanks.values():
        for ch in (tank.depth1, tank.depth2, tank.depth3):
            data.latest_temperatures_f[ch] = 150.0
    for ch in (HCN.buffer.depth1, HCN.buffer.depth2, HCN.buffer.depth3):
        data.latest_temperatures_f[ch] = 150.0


def test_main_loop_pass_survives_the_first_forecast(app: ScadaApp) -> None:
    actor = app.get_communicator_as_type(CoreNodeNames.derived_generator, DerivedGenerator)
    assert actor is not None
    hold_forecast(actor, a_day_of_forecast(actor))
    actor.weather_forecast = a_weather_forecast(actor)
    hot_tanks(actor)

    usable_wh = actor.compute_usable_energy_wh()
    assert isinstance(usable_wh, int) and usable_wh > 0

    sent: list = []
    actor._send = lambda message: sent.append(message)
    actor._send_to = lambda dst, payload, src=None: sent.append((dst.name, payload))
    for dc in actor.system_models:
        actor.handle_system_model(dc)
    assert sent, "the pass emits its derived readings"


def test_usable_energy_does_not_depend_on_the_dispatch_hold(app: ScadaApp) -> None:
    """A held house still has a buffer and a forecast; the estimate is a
    fact about the plant and the hold is a fact about dispatch."""
    actor = app.get_communicator_as_type(CoreNodeNames.derived_generator, DerivedGenerator)
    assert actor is not None
    hold_forecast(actor, a_day_of_forecast(actor))
    actor.weather_forecast = a_weather_forecast(actor)
    hot_tanks(actor)
    actor.data.ops = actor.ops.model_copy(
        update={"DispatchHold": DispatchHold(OperatorHold=True, ServiceContractBroken=True)}
    )

    usable_wh = actor.compute_usable_energy_wh()
    assert isinstance(usable_wh, int) and usable_wh > 0

    sent: list = []
    actor._send = lambda message: sent.append(message)
    actor._send_to = lambda dst, payload, src=None: sent.append((dst.name, payload))
    for dc in actor.system_models:
        actor.handle_system_model(dc)
    assert any(
        isinstance(p, SingleReading) and p.ChannelName == HCN.usable_energy for _, p in sent
    ), sent


def read_plant(scada, actor: DerivedGenerator, fahrenheit: float) -> None:
    """Tank layers and the buffer, as the scada receives them. FahrenheitX100."""
    names = [
        layer
        for tank in actor.layout.store_tanks.values()
        for layer in (tank.depth1, tank.depth2, tank.depth3)
    ]
    names.extend(dispatch_channels(actor.layout))
    now_ms = int(time.time() * 1000)
    for name in names:
        scada.process_single_reading(
            scada.node,
            SingleReading(ChannelName=name, Value=round(fahrenheit * 100), ScadaReadTimeUnixMs=now_ms),
        )


def published_usable_wh(actor: DerivedGenerator, scada) -> int:
    """The generator's minute pass, delivered back through the scada the way a running loop does."""
    sent: list = []
    actor._send_to = lambda dst, payload, src=None: sent.append(payload)
    usable = next(dc for dc in actor.system_models if dc.Name == HCN.usable_energy)
    actor.handle_system_model(usable)
    [reading] = [p for p in sent if isinstance(p, SingleReading) and p.ChannelName == HCN.usable_energy]
    scada.process_single_reading(actor.node, reading)
    return reading.Value


def test_a_dormant_house_with_no_ally_loop_follows_a_cooling_store(app: ScadaApp) -> None:
    """LocalControl is Dormant and the app is not started, so the
    ally loop never runs. Readings still arrive at the scada. The generator's
    pass, which runs in every state, publishes usable-energy from the
    snapshot, and stores_empty follows it.

    A 79 F store against a 127 F required supply extracts nothing: more than
    10 F under, the model's own cutoff."""
    scada = app.scada
    actor = app.get_communicator_as_type(CoreNodeNames.derived_generator, DerivedGenerator)
    watch = app.get_communicator_as_type(CoreNodeNames.cold_watch, ColdWatch)
    local = app.get_communicator_as_type(CoreNodeNames.local_control, LocalControl)
    assert actor is not None and watch is not None and local is not None
    local._impl.top_state = LocalControlTopState.Dormant
    assert local.top_state == LocalControlTopState.Dormant

    hold_forecast(actor, a_day_of_forecast(actor).model_copy(update={"RswtF": [127.0] * 48}))
    actor.weather_forecast = a_weather_forecast(actor)

    read_plant(scada, actor, 150.0)
    hot_wh = published_usable_wh(actor, scada)
    assert hot_wh > 200
    assert watch.stores_empty() is False

    read_plant(scada, actor, 79.0)
    cold_wh = published_usable_wh(actor, scada)
    assert cold_wh < hot_wh
    assert cold_wh == 0
    assert watch.stores_empty() is True


def test_the_cold_watch_reads_usable_energy_without_the_overestimation(app: ScadaApp) -> None:
    """The usable-energy channel runs on local control's forecast, the one
    with LoadOverestimationPercent; the cold watch reads the house as
    forecast. A 130 F store against local control's 145 F required supply
    extracts nothing, more than 10 F under; against the house's 120 F it
    still holds energy, so the cold watch does not call it empty."""
    scada = app.scada
    actor = app.get_communicator_as_type(CoreNodeNames.derived_generator, DerivedGenerator)
    watch = app.get_communicator_as_type(CoreNodeNames.cold_watch, ColdWatch)
    assert actor is not None and watch is not None
    assert watch.usable_kwh == 0, "nothing before the channel's first value"

    day = a_day_of_forecast(actor)
    actor.data.heating_forecast = day.model_copy(update={"RswtF": [120.0] * 48})
    actor.data.local_control_heating_forecast = day.model_copy(update={"RswtF": [145.0] * 48})
    actor.weather_forecast = a_weather_forecast(actor)

    read_plant(scada, actor, 130.0)
    assert published_usable_wh(actor, scada) == 0
    assert actor.data.unboosted_usable_energy_wh is not None and actor.data.unboosted_usable_energy_wh > 0
    assert watch.usable_kwh == actor.data.unboosted_usable_energy_wh / 1000
    assert watch.is_storage_empty() is False

    actor.data.flush_channel_from_latest(HCN.usable_energy)
    assert watch.usable_kwh == 0, "a flatlined channel takes the house's value with it"


def test_buffer_only_usable_energy_is_one_tank_of_water(
    app: ScadaApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In BufferOnly the layers are the buffer's three depths and the water
    is one tank's worth; in AllTanks every store tank counts. On a house
    with two store tanks and every layer at one temperature, the estimate
    scales with the water, so buffer-only is half of all-tanks."""
    actor = app.get_communicator_as_type(CoreNodeNames.derived_generator, DerivedGenerator)
    assert actor is not None
    (tank,) = actor.layout.store_tanks.values()
    monkeypatch.setattr(actor.layout, "store_tanks", {1: tank, 2: tank})
    assert len(actor.layout.store_tanks) == 2
    hold_forecast(actor, a_day_of_forecast(actor))
    actor.weather_forecast = a_weather_forecast(actor)
    hot_tanks(actor)

    def usable_in(mode: SeasonalStorageMode) -> int:
        actor.data.ops = actor.ops.model_copy(
            update={"FamilyParams": actor.ops.FamilyParams.model_copy(update={"SeasonalStorageMode": mode})}
        )
        usable_wh = actor.compute_usable_energy_wh()
        assert isinstance(usable_wh, int) and usable_wh > 0
        return usable_wh

    all_tanks_wh = usable_in(SeasonalStorageMode.AllTanks)
    buffer_only_wh = usable_in(SeasonalStorageMode.BufferOnly)
    assert abs(buffer_only_wh * 2 - all_tanks_wh) <= 2, (buffer_only_wh, all_tanks_wh)


def test_a_forecast_is_due_when_none_is_held_or_the_held_one_starts_in_the_past(
    clocked_app: tuple[ScadaApp, ManualClock],
) -> None:
    """The forecast covers the hours after the one it was made in. Once the
    clock passes its first hour, a new one is due."""
    app, clock = clocked_app
    actor = app.get_communicator_as_type(CoreNodeNames.derived_generator, DerivedGenerator)
    assert actor is not None
    assert actor.forecast_is_due()
    actor.data.heating_forecast = a_day_of_forecast(actor, clock.now())
    actor.weather_forecast = a_weather_forecast(actor, clock.now())
    assert not actor.forecast_is_due()
    clock.advance(2 * 3600)
    assert actor.forecast_is_due()
    actor.data.heating_forecast = a_day_of_forecast(actor, clock.now())
    assert not actor.forecast_is_due()


@pytest.mark.asyncio
async def test_the_main_loop_fetches_again_when_the_forecast_is_due(
    clocked_app: tuple[ScadaApp, ManualClock], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The loop fetches once at start and again when the held forecast's
    first hour is behind the clock."""
    app, clock = clocked_app
    actor = app.get_communicator_as_type(CoreNodeNames.derived_generator, DerivedGenerator)
    assert actor is not None
    fetches = 0

    async def fetch(session) -> None:
        nonlocal fetches
        fetches += 1
        actor.data.heating_forecast = a_day_of_forecast(actor, clock.now())
        actor.weather_forecast = a_weather_forecast(actor, clock.now())

    monkeypatch.setattr(actor, "get_forecasts", fetch)
    monkeypatch.setattr(actor, "MAIN_LOOP_SLEEP_SECONDS", 0.01)
    monkeypatch.setattr(actor, "_send", lambda message: None)
    monkeypatch.setattr(actor, "_send_to", lambda dst, payload, src=None: None)
    task = asyncio.create_task(actor.main_loop(None))
    try:
        await asyncio.sleep(2.3)  # the loop's fixed 2 s pause after the first fetch
        assert fetches == 1
        clock.advance(2 * 3600)
        await asyncio.sleep(0.1)
        assert fetches == 2
        await asyncio.sleep(0.1)
        assert fetches == 2, "no fetch while the held forecast is current"
    finally:
        actor._stop_requested = True
        await task


MONDAY = datetime.datetime(2026, 1, 5)


def pin_clock(
    monkeypatch: pytest.MonkeyPatch, actor: DerivedGenerator, hour: int, day: int = 0
) -> datetime.datetime:
    """Pin the derived-generator module clock to `hour` on the day `day`
    days after Monday 2026-01-05, wall time in the actor's zone. Returns
    the pinned time."""
    fixed = actor.timezone.localize(MONDAY + datetime.timedelta(days=day, hours=hour))

    class FixedDatetime(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed if tz is None else fixed.astimezone(tz)

    monkeypatch.setattr(derived_generator, "datetime", FixedDatetime)
    return fixed


def a_day_of_distinct_loads(actor: DerivedGenerator, now_s: float) -> HeatingForecast:
    """Hourly for 24 h from the next hour, as the field's heating forecast
    is: a different small load every hour, so a sum over the wrong hours
    shows, and small enough that the store's maximum never caps it."""
    times = forecast_hours(now_s)[:24]
    return HeatingForecast(
        FromGNodeAlias=actor.layout.scada_g_node_alias,
        Time=times,
        AvgPowerKw=[0.01 * (i + 1) for i in range(24)],
        RswtF=[120.0] * 24,
        RswtDeltaTF=[20.0] * 24,
        WeatherUid=str(uuid.uuid4()),
        ForecastCreatedS=int(now_s),
    )


def versant_clock_rule_kwh(actor: DerivedGenerator, now: datetime.datetime) -> float:
    """The required energy as the Versant A-1 tariff states it by the clock:
    weekday on-peak 07:00-12:00 and 16:00-20:00, so a morning bucket at 7
    to 11, a midday gap at 12 to 15 and an afternoon bucket at 16 to 19,
    prepared for from 20:00 the evening before a weekday and from 12:00
    for the afternoon. The oracle the tariff-reading pass is held to on
    the fixture tariff."""
    forecast = actor.data.local_control_heating_forecast
    weather = actor.weather_forecast.next_hours(48, now_s=now.timestamp())
    times = [datetime.datetime.fromtimestamp(x, tz=actor.timezone) for x in forecast.Time]
    weather_times = [datetime.datetime.fromtimestamp(x, tz=actor.timezone) for x in weather.time]

    def bucket(lo: int, hi: int, values: list[float], at: list[datetime.datetime]) -> list[float]:
        return [v for t, v in zip(at, values) if lo <= t.hour <= hi]

    morning = sum(bucket(7, 11, forecast.AvgPowerKw, times))
    midday = sum(bucket(12, 15, forecast.AvgPowerKw, times))
    afternoon = sum(bucket(16, 19, forecast.AvgPowerKw, times))
    weekday, hour = now.weekday(), now.hour
    ops = actor.ops
    if ((weekday < 4 or weekday == 6) and hour >= 20) or (weekday < 5 and hour <= 6):
        midday_oat = min(bucket(12, 15, weather.oat_f, weather_times))
        midday_highest_rswt = max(bucket(12, 15, forecast.RswtF, times))
        midday_lwt = min(midday_highest_rswt * 1.3, ops.HeatingCurve.MaxEwtF)
        midday_cop = ops.CopCurve.Intercept + ops.CopCurve.LwtMinusOatCoeff * max(0, midday_lwt - midday_oat)
        afternoon_missing = afternoon - (0.8 * 4 * ops.HpMaxKwEl * midday_cop - midday)
        return morning + max(0, afternoon_missing)
    if weekday < 5 and 12 <= hour < 16:
        return afternoon
    return 0.0


@pytest.mark.parametrize("hp_max_kw_el", [None, 0.0], ids=["recharge-covers-the-afternoon", "no-recharge"])
@pytest.mark.parametrize("day", range(7), ids=["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"])
def test_required_energy_reads_the_fixture_tariff_as_the_clock_rule_states_it(
    app: ScadaApp, monkeypatch: pytest.MonkeyPatch, day: int, hp_max_kw_el: float | None
) -> None:
    """At every hour of every day of the week, the pass that asks the
    tariff for its windows gives the number the Versant clock rule gives,
    both when the midday recharge covers the afternoon and when the heat
    pump is given no power so the afternoon's whole need is stored."""
    actor = app.get_communicator_as_type(CoreNodeNames.derived_generator, DerivedGenerator)
    assert actor is not None
    hot_tanks(actor)
    if hp_max_kw_el is not None:
        monkeypatch.setattr(actor.data, "ops", actor.ops.model_copy(update={"HpMaxKwEl": hp_max_kw_el}))
    for hour in range(24):
        now = pin_clock(monkeypatch, actor, hour, day)
        hold_forecast(actor, a_day_of_distinct_loads(actor, now.timestamp()))
        actor.weather_forecast = a_weather_forecast(actor, now.timestamp())
        required_wh = actor.compute_required_energy_wh()
        expected_wh = versant_clock_rule_kwh(actor, now) * 1000
        assert isinstance(required_wh, int)
        assert abs(required_wh - expected_wh) <= 1, f"day {day} hour {hour}: {required_wh} vs {expected_wh}"


def afternoon_only_tariff(actor: DerivedGenerator, monkeypatch: pytest.MonkeyPatch) -> None:
    """The ops word's tariff with one OnPeak window a day, the 16:00 one."""
    d = actor.ops.model_dump(by_alias=True, exclude_none=True, mode="json")
    onpeak = next(p for p in d["Tariff"]["Periods"] if p["Period"] == "OnPeak")
    onpeak["Windows"] = [w for w in onpeak["Windows"] if w["Start"] == "16:00"]
    monkeypatch.setattr(actor.data, "ops", OperationalParams.model_validate(d))


@pytest.mark.parametrize(
    ("hour", "prepares"),
    [
        (21, False),  # the next window, tomorrow 16:00, is 19 h away
        (6, True),  # 10 h away: one window ahead, no midday gap
        (13, True),
        (17, False),  # on-peak
    ],
)
def test_required_energy_on_a_one_window_tariff_is_that_window_alone(
    app: ScadaApp, monkeypatch: pytest.MonkeyPatch, hour: int, prepares: bool
) -> None:
    """With one OnPeak window a day the pass stores that window's energy and
    nothing for a morning the tariff does not have."""
    actor = app.get_communicator_as_type(CoreNodeNames.derived_generator, DerivedGenerator)
    assert actor is not None
    hot_tanks(actor)
    afternoon_only_tariff(actor, monkeypatch)
    now = pin_clock(monkeypatch, actor, hour)
    hold_forecast(actor, a_day_of_distinct_loads(actor, now.timestamp()))
    actor.weather_forecast = a_weather_forecast(actor, now.timestamp())
    forecast = actor.data.local_control_heating_forecast
    window_kwh = sum(
        kw for t, kw in zip(forecast.Time, forecast.AvgPowerKw)
        if 16 <= datetime.datetime.fromtimestamp(t, tz=actor.timezone).hour <= 19
    )
    expected_wh = int(window_kwh * 1000) if prepares else 0
    assert abs(actor.compute_required_energy_wh() - expected_wh) <= 1


@pytest.mark.parametrize(
    ("day", "hour"),
    [(-5, 21), (-4, 6)],  # Wednesday 2025-12-31 evening; New Year's Day, a Thursday, before dawn
)
def test_required_energy_before_a_weekday_holiday_is_zero(
    app: ScadaApp, monkeypatch: pytest.MonkeyPatch, day: int, hour: int
) -> None:
    """A weekday holiday reads as Sunday in the tariff, so no on-peak window
    opens on it and the pass prepares for nothing."""
    actor = app.get_communicator_as_type(CoreNodeNames.derived_generator, DerivedGenerator)
    assert actor is not None
    hot_tanks(actor)
    now = pin_clock(monkeypatch, actor, hour, day)
    assert now.weekday() in (2, 3)
    hold_forecast(actor, a_day_of_distinct_loads(actor, now.timestamp()))
    actor.weather_forecast = a_weather_forecast(actor, now.timestamp())
    assert actor.compute_required_energy_wh() == 0


@pytest.mark.parametrize("hour", [10, 13, 21])
def test_required_energy_without_a_weather_forecast_says_so(
    app: ScadaApp, monkeypatch: pytest.MonkeyPatch, hour: int
) -> None:
    """A heating forecast with no weather forecast behind it is a defect,
    and the pass names it at every hour rather than only in the hours
    that read the weather."""
    actor = app.get_communicator_as_type(CoreNodeNames.derived_generator, DerivedGenerator)
    assert actor is not None
    hot_tanks(actor)
    now = pin_clock(monkeypatch, actor, hour)
    actor.data.local_control_heating_forecast = a_day_of_forecast(actor, now.timestamp())
    actor.weather_forecast = None
    with pytest.raises(RuntimeError, match="weather forecast"):
        actor.compute_required_energy_wh()


def forecast_at(actor: DerivedGenerator, rswt_by_wall_time: dict[tuple[int, int], float]) -> HeatingForecast:
    """One forecast hour per `(days after Monday, hour)` key, carrying that
    required supply temperature."""
    times = [
        int(actor.timezone.localize(MONDAY + datetime.timedelta(days=d, hours=h)).timestamp())
        for d, h in rswt_by_wall_time
    ]
    return HeatingForecast(
        FromGNodeAlias=actor.layout.scada_g_node_alias,
        Time=times,
        AvgPowerKw=[3.0] * len(times),
        RswtF=list(rswt_by_wall_time.values()),
        RswtDeltaTF=[20.0] * len(times),
        WeatherUid=str(uuid.uuid4()),
        ForecastCreatedS=min(times) - 3600,
    )


@pytest.mark.parametrize(
    ("now_hour", "rswt_by_wall_time", "expected_rwt"),
    [
        # Evening, morning window ahead: both weekday windows count, so Tuesday
        # 08:00 (170 F) sets the bar and 150 F water gives up nothing.
        (21, {(0, 17): 140.0, (1, 8): 170.0}, 150.0),
        # A Saturday 08:00 hour is not on-peak in the ops word's windows, and
        # neither is a weekday 13:00: only Tuesday 17:00 (140 F) counts.
        (21, {(1, 17): 140.0, (5, 8): 170.0, (1, 13): 180.0}, 140.0),
        # Midday: only the afternoon window counts, Tuesday 08:00 does not.
        (13, {(0, 17): 140.0, (1, 8): 170.0}, 140.0),
    ],
)
def test_rwt_f_takes_its_onpeak_hours_from_the_ops_word(
    app: ScadaApp, monkeypatch: pytest.MonkeyPatch,
    now_hour: int, rswt_by_wall_time: dict[tuple[int, int], float], expected_rwt: float,
) -> None:
    actor = app.get_communicator_as_type(CoreNodeNames.derived_generator, DerivedGenerator)
    assert actor is not None
    pin_clock(monkeypatch, actor, now_hour)
    actor.data.heating_forecast = forecast_at(actor, rswt_by_wall_time)
    monkeypatch.setattr(actor, "delta_T", lambda swt: 10.0)
    assert actor.rwt_f(150.0) == expected_rwt


@pytest.mark.parametrize(
    ("now_day", "now_hour", "rswt_by_wall_time", "expected_rwt"),
    [
        # Friday evening: the 48 hours ahead are the weekend, with no on-peak
        # hour. The tariff's clock hours count on any day, so Saturday 08:00
        # (170 F) sets the bar; Saturday 13:00 is outside them.
        (4, 21, {(5, 8): 170.0, (5, 13): 180.0, (6, 17): 140.0}, 150.0),
        # Saturday midday: Monday 08:00 is on-peak but not an afternoon hour,
        # so no on-peak hour counts and Saturday 17:00 (140 F) sets the bar.
        (5, 13, {(5, 17): 140.0, (6, 8): 170.0, (7, 8): 175.0}, 140.0),
    ],
)
def test_rwt_f_with_no_onpeak_hour_ahead_takes_the_tariff_clock_hours_on_any_day(
    app: ScadaApp, monkeypatch: pytest.MonkeyPatch,
    now_day: int, now_hour: int,
    rswt_by_wall_time: dict[tuple[int, int], float], expected_rwt: float,
) -> None:
    actor = app.get_communicator_as_type(CoreNodeNames.derived_generator, DerivedGenerator)
    assert actor is not None
    pin_clock(monkeypatch, actor, now_hour, now_day)
    actor.data.heating_forecast = forecast_at(actor, rswt_by_wall_time)
    monkeypatch.setattr(actor, "delta_T", lambda swt: 10.0)
    assert actor.rwt_f(150.0) == expected_rwt


def test_rwt_f_follows_a_changed_window(app: ScadaApp, monkeypatch: pytest.MonkeyPatch) -> None:
    actor = app.get_communicator_as_type(CoreNodeNames.derived_generator, DerivedGenerator)
    assert actor is not None
    pin_clock(monkeypatch, actor, 21)
    actor.data.heating_forecast = forecast_at(actor, {(1, 8): 170.0, (1, 17): 140.0})
    monkeypatch.setattr(actor, "delta_T", lambda swt: 10.0)
    afternoon_only_tariff(actor, monkeypatch)
    assert actor.rwt_f(150.0) == 140.0


def test_an_energy_pass_asks_the_tariff_once(app: ScadaApp, monkeypatch: pytest.MonkeyPatch) -> None:
    """A layer loop calls rwt_f a few hundred times and every call shares
    one required supply temperature, so the pass walks the forecast through
    the tariff schedule once: the walk is the whole cost of a call, and a
    pass that repeats it per call runs on the event loop long enough on a
    Pi to miss the systemd watchdog. The hoisted pass gives the same energy
    as one that recomputes per call."""
    actor = app.get_communicator_as_type(CoreNodeNames.derived_generator, DerivedGenerator)
    assert actor is not None
    hot_tanks(actor)
    now = pin_clock(monkeypatch, actor, 21, 1)
    hold_forecast(actor, a_day_of_distinct_loads(actor, now.timestamp()))
    actor.weather_forecast = a_weather_forecast(actor, now.timestamp())
    evaluations = 0
    real_required_swt_f = actor.required_swt_f

    def counted(forecast: HeatingForecast | None = None) -> float:
        nonlocal evaluations
        evaluations += 1
        return real_required_swt_f(forecast)

    monkeypatch.setattr(actor, "required_swt_f", counted)
    required_wh = actor.compute_required_energy_wh()
    assert evaluations == 1
    usable_wh = actor.compute_usable_energy_wh()
    assert evaluations == 2
    assert required_wh is not None and usable_wh is not None and usable_wh > 0

    real_rwt_f = actor.rwt_f
    monkeypatch.setattr(
        actor, "rwt_f",
        lambda swt_f, forecast=None, required_swt=None: real_rwt_f(swt_f, forecast),
    )
    assert actor.compute_required_energy_wh() == required_wh
    assert actor.compute_usable_energy_wh() == usable_wh


@pytest.mark.asyncio
async def test_a_forecast_filled_for_want_of_a_wind_series_raises_a_warning_glitch(sim_weather_app: ScadaApp) -> None:
    """The weather source answers a seasonal fill and names the wind series
    it was missing: the generator still makes its heating forecast, on the
    template, and sends one Warning glitch naming the series."""
    app = sim_weather_app
    actor = app.get_communicator_as_type(CoreNodeNames.derived_generator, DerivedGenerator)
    assert actor is not None
    weather = app.weather_source
    assert isinstance(weather, SimWeatherSource)
    now_s = time.time()
    template = WeatherSeasonalTemplateGt(
        LocationAlias=weather.bundle.LocationAlias,
        TempByMonth=[2000] * 12,
        Start="2026-01-01T00:00:00Z",
        Id=str(uuid.uuid4()),
    )
    fill = seasonal_fill(weather.bundle, template, now_s)

    async def filled(session):
        weather.missing_quantities = [Quantity.WindSpeed]
        return fill

    weather.forecast = filled  # type: ignore[method-assign]
    actor.first_required_energy_update_done = True
    sent: list = []
    actor._send_to = lambda dst, payload, src=None: sent.append(payload)
    async with aiohttp.ClientSession() as session:
        await actor.get_forecasts(session)
    glitches = [(g.Type, g.Summary) for g in sent if isinstance(g, Glitch)]
    assert glitches == [(LogLevel.Warning, "weather-series-missing")]
    details = next(g.Details for g in sent if isinstance(g, Glitch))
    assert "WindSpeed" in details and weather.bundle.Name in details
    assert actor.data.heating_forecast is not None
    assert actor.weather_forecast is fill


@pytest.mark.asyncio
async def test_only_local_control_reads_the_overestimated_load(sim_weather_app: ScadaApp) -> None:
    """One load forecast, two heating forecasts: local control's carries
    the ops word's LoadOverestimationPercent; the leaf ally, the cold watch
    and the LTN's copy are the house as forecast."""
    app = sim_weather_app
    actor = app.get_communicator_as_type(CoreNodeNames.derived_generator, DerivedGenerator)
    local = app.get_communicator_as_type(CoreNodeNames.local_control, LocalControl)
    ally = app.get_communicator_as_type(CoreNodeNames.leaf_ally, LeafAlly)
    watch = app.get_communicator_as_type(CoreNodeNames.cold_watch, ColdWatch)
    assert actor is not None and local is not None and ally is not None and watch is not None
    actor.data.ops = actor.ops.model_copy(update={"LoadOverestimationPercent": 20})
    actor.first_required_energy_update_done = True
    sent: list = []
    actor._send_to = lambda dst, payload, src=None: sent.append(payload)
    async with aiohttp.ClientSession() as session:
        await actor.get_forecasts(session)

    house = actor.data.heating_forecast
    boosted = actor.data.local_control_heating_forecast
    assert house is not None and boosted is not None
    assert house.Time == boosted.Time
    assert any(load > 0 for load in house.AvgPowerKw)
    assert boosted.AvgPowerKw == [round(load * 1.2, 2) for load in house.AvgPowerKw]
    assert local._impl.heating_forecast is boosted
    assert ally._impl.heating_forecast is house
    assert watch.heating_forecast is house
    assert [p for p in sent if isinstance(p, HeatingForecast)] == [house]


def test_the_room_temperature_is_read_on_each_zones_primary_circuit(sim_weather_app: ScadaApp) -> None:
    """Before any zone reads, the heating curve's DdRoomTempF; once a zone's
    primary-circuit sensor has a value, the warmest of the zones."""
    app = sim_weather_app
    actor = app.get_communicator_as_type(CoreNodeNames.derived_generator, DerivedGenerator)
    assert actor is not None
    assert actor.room_temp_f() == float(actor.ops.HeatingCurve.DdRoomTempF)

    circuits = {c.CircuitPosition: c for c in actor.layout.hydronic.ZoneCallCircuits}
    channels = [circuits[z.PrimaryCircuitPosition].TempChannelName for z in actor.layout.hydronic.Zones]
    assert channels and all(ch is not None for ch in channels)
    now_ms = int(time.time() * 1000)
    for ch in channels:
        raw = actor.layout.channel_registry.temperature_from_f(ch, 68.4).raw
        app.scada.process_single_reading(
            app.scada.node, SingleReading(ChannelName=ch, Value=raw, ScadaReadTimeUnixMs=now_ms)
        )
    assert actor.room_temp_f() == 68.4


@pytest.mark.asyncio
async def test_the_forecast_starts_at_the_next_hour_and_records_the_hour_that_ended(
    sim_weather_app: ScadaApp,
) -> None:
    """get_forecasts files the rolling-hour distribution energy under the
    hour that just ended, and the heating forecast it publishes runs from the
    next whole hour for FORECAST_HOURS hours."""
    app = sim_weather_app
    actor = app.get_communicator_as_type(CoreNodeNames.derived_generator, DerivedGenerator)
    assert actor is not None
    actor.first_required_energy_update_done = True
    actor._send_to = lambda dst, payload, src=None: None
    now_ms = int(time.time() * 1000)
    app.scada.process_single_reading(
        actor.node,
        SingleReading(ChannelName=HCN.last_hour_dist_energy, Value=2500, ScadaReadTimeUnixMs=now_ms),
    )
    before_s = time.time()
    async with aiohttp.ClientSession() as session:
        await actor.get_forecasts(session)
    hour_end_s = int(before_s) // 3600 * 3600

    assert actor.load_history.dist_kwh == [(hour_end_s - 3600, 2.5)]
    [(oat_hour_s, oat_f)] = actor.load_history.oat_f
    assert oat_hour_s == hour_end_s - 3600 and oat_f == 30.0
    house = actor.data.heating_forecast
    assert house is not None
    assert house.Time[0] == hour_end_s + 3600
    assert len(house.Time) == 24 and house.Time == sorted(house.Time)
    assert all(b - a == 3600 for a, b in zip(house.Time, house.Time[1:]))



def test_circulator_running_emits_on_change_and_on_the_period(
    hazel_app: ScadaApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """secondary-pump-running reads 1 above ThresholdW and 0 at or below it,
    and goes to the scada on every change and on each period boundary."""
    actor = hazel_app.get_communicator_as_type(CoreNodeNames.derived_generator, DerivedGenerator)
    dc = actor.layout.derived_channels[HCN.secondary_pump_running]
    assert dc.Strategy == "circulator-running"
    threshold = dc.Parameters["ThresholdW"]
    sent: list[SingleReading] = []
    monkeypatch.setattr(actor, "_send_to", lambda dst, msg: sent.append(msg))

    def pump_pwr(watts: int) -> SingleReading:
        return SingleReading(
            ChannelName=HCN.secondary_pump_pwr,
            Value=watts,
            ScadaReadTimeUnixMs=int(time.time() * 1000),
        )

    # First reading always emits; a repeat of the same state does not.
    actor.handle_circulator_running(dc, pump_pwr(0))
    actor.handle_circulator_running(dc, pump_pwr(threshold))
    assert [r.Value for r in sent] == [0]
    # Crossing the threshold emits 1; back down emits 0.
    actor.handle_circulator_running(dc, pump_pwr(threshold + 1))
    actor.handle_circulator_running(dc, pump_pwr(threshold + 1))
    actor.handle_circulator_running(dc, pump_pwr(threshold))
    assert [r.Value for r in sent] == [0, 1, 0]
    assert all(r.ChannelName == HCN.secondary_pump_running for r in sent)
    # An unchanged state emits again once the period boundary passes.
    actor.next_period_boundary_ts[dc.Name] = time.time() - 1
    actor.handle_circulator_running(dc, pump_pwr(0))
    assert [r.Value for r in sent] == [0, 1, 0, 0]
    assert actor.next_period_boundary_ts[dc.Name] > time.time()


def test_rolling_dist_energy_emits_nothing_until_sixty_minutes_exist(
    clocked_app: tuple[ScadaApp, ManualClock],
) -> None:
    app, clock = clocked_app
    actor = app.get_communicator_as_type(CoreNodeNames.derived_generator, DerivedGenerator)
    assert actor is not None
    (dc,) = actor.rolling_dist_energy_channels
    assert dc.Name == "last-hour-dist-energy"

    sent: list = []
    actor._send_to = lambda dst, payload, src=None: sent.append(payload)

    actor.tick_rolling_dist_energy(dc)
    assert sent == []

    end_minute = actor._rolling_dist_minute_start_s(clock.now())
    actor._rolling_dist_add_wh(end_minute * 1000, (end_minute + 60) * 1000, 0.0)
    assert actor._rolling_dist_minute_wh[end_minute] == 0.0
    actor._rolling_dist_minute_wh[end_minute - 60] = 50.0
    actor.tick_rolling_dist_energy(dc)
    assert sent == []


def test_rolling_dist_energy_integrates_flow_and_temps(
    clocked_app: tuple[ScadaApp, ManualClock],
) -> None:
    app, clock = clocked_app
    actor = app.get_communicator_as_type(CoreNodeNames.derived_generator, DerivedGenerator)
    assert actor is not None
    t0_ms = int(clock.now() * 1000)

    def reading(ch: str, value: int, ms: int) -> None:
        actor.handle_input_reading(
            actor.layout.node(CoreNodeNames.derived_generator),
            SingleReading(ChannelName=ch, Value=value, ScadaReadTimeUnixMs=ms),
        )

    reading(HCN.dist_flow, 400, t0_ms)
    reading(HCN.dist_swt, 5000, t0_ms)
    reading(HCN.dist_rwt, 4000, t0_ms)

    clock.advance(60)
    actor._rolling_dist_integrate_buffers(int(clock.now() * 1000))

    end_minute = actor._rolling_dist_minute_start_s(clock.now())
    minute = actor._rolling_dist_minute_start_s(t0_ms / 1000)
    assert minute in actor._rolling_dist_minute_wh
    expected_wh = int(
        actor._rolling_dist_power_kw(
            {HCN.dist_flow: 400, HCN.dist_swt: 5000, HCN.dist_rwt: 4000}
        )
        * 60
        / 3.6
    )
    assert abs(actor._rolling_dist_minute_wh[minute] - expected_wh) <= 1
    assert expected_wh > 0

    window = actor.ROLLING_DIST_WINDOW_MINUTES
    for i in range(1, window + 1):
        actor._rolling_dist_minute_wh[end_minute - 60 * i] = float(expected_wh)
    (dc,) = actor.rolling_dist_energy_channels
    sent: list = []
    actor._send_to = lambda dst, payload, src=None: sent.append(payload)
    actor.tick_rolling_dist_energy(dc)
    assert len(sent) == 1
    assert sent[0].ChannelName == "last-hour-dist-energy"
    assert sent[0].Value == expected_wh * window


# The house deficit (gw_spaceheat/house_deficit.py), on willow's one zone, "main".
def deficit_actor(app: ScadaApp, enabled: bool = False) -> tuple[DerivedGenerator, list[SingleReading]]:
    from house_deficit import DeficitConfig

    actor = app.get_communicator_as_type(CoreNodeNames.derived_generator, DerivedGenerator)
    assert actor is not None
    assert [dc.Name for dc in actor.house_deficit_channels] == [HCN.house_deficit]
    actor.deficit_config = DeficitConfig(max_kwh=4.0, k_f_per_kwh=(0.5,), enabled=enabled)
    emitted: list[SingleReading] = []
    actor.emit_derived = emitted.append  # type: ignore[method-assign]
    return actor, emitted


def read(app: ScadaApp, actor: DerivedGenerator, channel: str, value: int) -> None:
    app.scada.process_single_reading(
        actor.node, SingleReading(ChannelName=channel, Value=value, ScadaReadTimeUnixMs=int(time.time() * 1000))
    )


def hour_just_ended(actor: DerivedGenerator, start_kwh: float, dist_wh: float) -> int:
    """The actor as it is before the first tick of an hour: the hour that
    ended started at ``start_kwh``, was forecast 6 kWh of load and measured
    ``dist_wh``, none of it counted yet. Returns the new hour's start."""
    hour_s = int(time.time()) // 3600 * 3600
    actor.deficit_kwh = start_kwh
    actor._deficit_hour_s = hour_s - 3600
    actor._deficit_hour_start_kwh = start_kwh
    actor._deficit_counted_until_s = hour_s - 3600
    actor._load_est_kwh_by_hour[hour_s - 3600] = 6.0
    actor._rolling_dist_minute_wh = {m: dist_wh / 60 for m in range(hour_s - 3600, hour_s, 60)}
    return hour_s


def test_the_house_deficit_takes_the_hours_missing_heat_once(sim_weather_app: ScadaApp) -> None:
    from house_deficit import carried_deficit_kwh, load_deficit

    app = sim_weather_app
    actor, emitted = deficit_actor(app)
    [dc] = actor.house_deficit_channels
    hour_s = hour_just_ended(actor, start_kwh=1.0, dist_wh=3000)
    read(app, actor, HCN.last_hour_dist_energy, 3000)

    actor.tick_house_deficit(dc)
    rho = actor.ops.HeatingCurve.RhoTimes100 / 100
    expected = carried_deficit_kwh(1.0, 6.0, 3.0, rho, 4.0)
    assert expected > 1.0
    assert actor.deficit_kwh == pytest.approx(expected)
    assert actor._deficit_carry_kwh == pytest.approx(expected - 1.0)
    assert emitted[-1].ChannelName == HCN.house_deficit and emitted[-1].Value == round(expected * 1000)
    assert load_deficit(actor.deficit_file, time.time()) == pytest.approx(expected)
    # The new hour starts from it.
    assert actor._deficit_hour_s == hour_s
    assert actor._deficit_hour_start_kwh == pytest.approx(expected)

    # The hour that ended is not counted again.
    actor.tick_house_deficit(dc)
    assert actor.deficit_kwh == pytest.approx(expected)
    assert len(emitted) == 2


def test_the_house_deficit_grows_within_the_hour(sim_weather_app: ScadaApp) -> None:
    """The LTN asks the FLO minutes before the hour ends: the channel then has
    the heat missing so far."""
    app = sim_weather_app
    actor, _ = deficit_actor(app)
    [dc] = actor.house_deficit_channels
    minute_s = int(time.time()) // 60 * 60
    hour_s = minute_s // 3600 * 3600
    actor._deficit_hour_s = hour_s
    actor._deficit_hour_start_kwh = 0.0
    actor._deficit_counted_until_s = minute_s - 1200
    actor._load_est_kwh_by_hour.update({hour_s - 3600: 6.0, hour_s: 6.0})
    actor._rolling_dist_minute_wh = {m: 0.0 for m in range(minute_s - 1200, minute_s, 60)}
    actor.tick_house_deficit(dc)
    rho = actor.ops.HeatingCurve.RhoTimes100 / 100
    assert actor.deficit_kwh == pytest.approx(6.0 / 3 / rho)


def test_a_zone_below_setpoint_and_the_missing_heat_are_not_added(sim_weather_app: ScadaApp) -> None:
    """Both measure the same heat: the deficit is the larger of the two."""
    app = sim_weather_app
    actor, _ = deficit_actor(app)
    [dc] = actor.house_deficit_channels
    registry = actor.layout.channel_registry
    read(app, actor, "zone1-main-temp", registry.temperature_from_f("zone1-main-temp", 67.0).raw)
    read(app, actor, "zone1-main-set", registry.temperature_from_f("zone1-main-set", 68.0).raw)
    rho = actor.ops.HeatingCurve.RhoTimes100 / 100
    # 1.5 kWh missing over the hour; the zone, 1 F below, says 2 kWh and had raised it mid-hour.
    hour_just_ended(actor, start_kwh=0.0, dist_wh=(6.0 / rho - 1.5) * 1000)
    actor.deficit_kwh = 2.0
    actor.tick_house_deficit(dc)
    assert actor.deficit_kwh == pytest.approx(2.0, abs=0.05)
    assert actor._deficit_hour_start_kwh == actor.deficit_kwh


def test_the_house_deficit_is_kept_when_the_hours_load_forecast_is_missing(sim_weather_app: ScadaApp) -> None:
    app = sim_weather_app
    actor, _ = deficit_actor(app)
    [dc] = actor.house_deficit_channels
    hour_just_ended(actor, start_kwh=1.0, dist_wh=3000)
    actor._load_est_kwh_by_hour.clear()
    read(app, actor, HCN.last_hour_dist_energy, 3000)
    actor.tick_house_deficit(dc)
    assert actor.deficit_kwh == 1.0 and actor._deficit_carry_kwh == 0.0


def test_the_house_deficit_is_zero_while_the_zones_are_satisfied(sim_weather_app: ScadaApp) -> None:
    """Whatever the missing heat or the zone temperatures say."""
    from house_deficit import RESET_WINDOW_S

    app = sim_weather_app
    actor, emitted = deficit_actor(app)
    [dc] = actor.house_deficit_channels
    registry = actor.layout.channel_registry
    read(app, actor, "zone1-main-temp", registry.temperature_from_f("zone1-main-temp", 67.0).raw)
    read(app, actor, "zone1-main-set", registry.temperature_from_f("zone1-main-set", 68.0).raw)
    hour_just_ended(actor, start_kwh=1.0, dist_wh=1000)
    read(app, actor, HCN.last_hour_dist_energy, 1000)
    now_ms = int(time.time() * 1000)
    actor.heat_call_history.record("zone1-main-heat-call", now_ms - (RESET_WINDOW_S + 60) * 1000, 0)
    actor.tick_house_deficit(dc)
    assert actor.deficit_kwh == 0.0 and emitted[-1].Value == 0
    assert actor._deficit_hour_start_kwh == 0.0 and actor._deficit_missing_kwh == 0.0
    # The load history takes the distribution energy as it is.
    assert actor._deficit_carry_kwh == 0.0


def test_the_house_deficit_resets_once_the_zones_stop_calling(sim_weather_app: ScadaApp) -> None:
    from house_deficit import RESET_WINDOW_S

    app = sim_weather_app
    actor, emitted = deficit_actor(app)
    [dc] = actor.house_deficit_channels
    actor.deficit_kwh = 2.0
    now_ms = int(time.time() * 1000)
    # Calling through the window: kept.
    actor.heat_call_history.record("zone1-main-heat-call", now_ms - (RESET_WINDOW_S + 60) * 1000, 1)
    actor.tick_house_deficit(dc)
    assert actor.deficit_kwh == 2.0
    # Satisfied for the last 2 of 15 minutes is still 13/15 calling: kept.
    actor.heat_call_history.record("zone1-main-heat-call", now_ms - 120_000, 0)
    actor.tick_house_deficit(dc)
    assert actor.deficit_kwh == 2.0
    # Satisfied for the last 4 of 15 minutes: 11/15 calling, below 0.8, reset.
    actor.heat_call_history.changes["zone1-main-heat-call"] = [
        (now_ms - (RESET_WINDOW_S + 60) * 1000, 1),
        (now_ms - 240_000, 0),
    ]
    actor.tick_house_deficit(dc)
    assert actor.deficit_kwh == 0.0 and emitted[-1].Value == 0


def test_a_zone_below_setpoint_raises_the_house_deficit(sim_weather_app: ScadaApp) -> None:
    app = sim_weather_app
    actor, emitted = deficit_actor(app)
    [dc] = actor.house_deficit_channels
    registry = actor.layout.channel_registry
    read(app, actor, "zone1-main-temp", registry.temperature_from_f("zone1-main-temp", 67.0).raw)
    read(app, actor, "zone1-main-set", registry.temperature_from_f("zone1-main-set", 68.0).raw)
    actor.tick_house_deficit(dc)
    # 1 F below at 0.5 F per kWh.
    assert actor.deficit_kwh == pytest.approx(2.0, abs=0.05)
    # Never above the max.
    read(app, actor, "zone1-main-temp", registry.temperature_from_f("zone1-main-temp", 60.0).raw)
    actor.tick_house_deficit(dc)
    assert actor.deficit_kwh == 4.0 and emitted[-1].Value == 4000


def test_the_heating_forecast_repays_the_deficit_only_when_enabled(sim_weather_app: ScadaApp) -> None:
    from house_deficit import RSWT_RAISE_MAX_F

    actor, _ = deficit_actor(sim_weather_app)
    times = [(int(time.time()) // 3600 + 1 + i) * 3600 for i in range(3)]
    loads = [4.0, 4.0, 4.0]
    plain = actor.heating_forecast_from(times, loads, 68.0)
    raised = actor.heating_forecast_from(times, loads, 68.0, deficit_kwh=50.0)
    assert raised.RswtF[0] == pytest.approx(plain.RswtF[0] + RSWT_RAISE_MAX_F)
    assert raised.RswtF[1:] == plain.RswtF[1:]
    assert raised.AvgPowerKw == plain.AvgPowerKw


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_the_forecast_files_the_hours_load_and_the_carry_when_enabled(
    sim_weather_app: ScadaApp, enabled: bool
) -> None:
    app = sim_weather_app
    actor, _ = deficit_actor(app, enabled=enabled)
    actor.first_required_energy_update_done = True
    actor._send_to = lambda dst, payload, src=None: None
    actor.deficit_kwh = 3.0
    actor._deficit_carry_kwh = 1.5
    read(app, actor, HCN.last_hour_dist_energy, 2500)
    before_s = time.time()
    async with aiohttp.ClientSession() as session:
        await actor.get_forecasts(session)
    hour_end_s = int(before_s) // 3600 * 3600
    # The sim's forecast starts at the next hour: its load is filed for when that hour ends.
    assert hour_end_s + 3600 in actor._load_est_kwh_by_hour
    # Shadow mode leaves the history and the RSWT alone.
    assert actor.load_history.dist_kwh == [(hour_end_s - 3600, 4.0 if enabled else 2.5)]
    house = actor.data.heating_forecast
    lc = actor.data.local_control_heating_forecast
    assert house is not None and lc is not None
    plain = actor.heating_forecast_from(list(house.Time), list(house.AvgPowerKw), actor.warmest_zone_setpoint_f())
    assert (house.RswtF[0] > plain.RswtF[0]) is enabled


# The near-term-rswt channel: the RSWT the actor running the house judges the buffer against.
def emitted_near_term_rswt(app: ScadaApp, auto_state: MainAutoState, forecasts: bool = True) -> list[SingleReading]:
    """What one pass emits with `auto_state` running the house. The house as
    forecast peaks at 125.25 F in its next three hours and local control's at
    140 F; both are higher in the fourth hour, which does not count."""
    actor = app.get_communicator_as_type(CoreNodeNames.derived_generator, DerivedGenerator)
    assert actor is not None
    [dc] = actor.near_term_rswt_channels
    assert dc.Name == HCN.near_term_rswt
    if forecasts:
        day = a_day_of_forecast(actor)
        later = [170.0] * 45
        actor.data.heating_forecast = day.model_copy(update={"RswtF": [120.0, 125.25, 110.0, *later]})
        actor.data.local_control_heating_forecast = day.model_copy(update={"RswtF": [130.0, 135.0, 140.0, *later]})
    app.scada.auto_state = auto_state
    emitted: list[SingleReading] = []
    actor.emit_derived = emitted.append  # type: ignore[method-assign]
    actor.handle_near_term_rswt(dc)
    return emitted


@pytest.mark.parametrize(
    ("auto_state", "expected"),
    [(MainAutoState.LocalControl, 14000), (MainAutoState.LeafTransactiveNode, 12525)],
)
def test_near_term_rswt_is_on_the_forecast_of_the_actor_in_charge(
    app: ScadaApp, auto_state: MainAutoState, expected: int
) -> None:
    [reading] = emitted_near_term_rswt(app, auto_state)
    assert (reading.ChannelName, reading.Value) == (HCN.near_term_rswt, expected)


def test_near_term_rswt_is_silent_in_admin(app: ScadaApp) -> None:
    assert emitted_near_term_rswt(app, MainAutoState.Dormant) == []


def test_near_term_rswt_is_silent_before_the_first_forecast(app: ScadaApp) -> None:
    assert emitted_near_term_rswt(app, MainAutoState.LocalControl, forecasts=False) == []


def test_near_term_rswt_is_silent_when_not_heating(app: ScadaApp) -> None:
    app.scada.data.ops = app.scada.data.ops.model_copy(update={"ServiceMode": ServiceMode.Cooling})
    assert emitted_near_term_rswt(app, MainAutoState.LocalControl) == []


def hazel_with_secondary_pump_on_a_ct(tmp_path: Path, parameters: dict) -> ScadaApp:
    """The hazel app with its secondary circulator run from a CT current
    channel on secondary-btu instead of the meter's power channel, and the
    running channel's Parameters as given."""
    layout = json.loads((CONFIG / "gw.house0.no.sieg.hazel.layout.json").read_text())
    ops = json.loads((CONFIG / "gw.house0.no.sieg.hazel.operational.params.json").read_text())
    ct = "secondary-pump-ct-fundamental"
    circ = next(c for c in layout["Hydronic"]["Circulators"] if c["PumpNodeName"] == "secondary-pump")
    del circ["PowerChannelName"]
    circ["CtChannelName"] = ct
    layout["ShNodes"].append({
        "TypeName": "spaceheat.node.gt", "Version": "304", "Name": ct,
        "ActorClass": "NoActor", "DisplayName": "Secondary Pump Ct Fundamental",
        "ShNodeId": str(uuid.uuid4()),
    })
    a_channel = layout["DataChannels"][0]
    layout["DataChannels"].append({
        "TypeName": "data.channel.gt", "Version": "004", "Name": ct,
        "DisplayName": "Secondary Pump Ct Fundamental Rms Micro Amps",
        "AboutNodeName": ct, "CapturedByNodeName": "secondary-btu",
        "TelemetryName": "CurrentRmsMicroAmps", "Quantity": "Current",
        "TerminalAssetAlias": a_channel["TerminalAssetAlias"], "Id": str(uuid.uuid4()),
    })
    running = next(d for d in layout["DerivedChannels"] if d["Name"] == HCN.secondary_pump_running)
    running["InputChannelNames"] = [ct]
    running["Parameters"] = parameters
    ops["CaptureTuningList"].append({
        "TypeName": "capture.tuning", "Version": "000", "ChannelName": ct,
        "CapturePeriodS": 300, "AsyncCapture": True, "AsyncCaptureDelta": 20000,
    })
    (tmp_path / "layout.json").write_text(json.dumps(layout))
    (tmp_path / "ops.json").write_text(json.dumps(ops))
    settings = ScadaApp.get_settings()
    settings.paths.hardware_layout = tmp_path / "layout.json"
    settings.paths.operational_params = tmp_path / "ops.json"
    settings.paths.mkdirs()
    app = ScadaApp(app_settings=settings)
    app.instantiate()
    return app


def test_circulator_running_over_a_ct_reads_threshold_micro_amps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A running channel whose input is a CT current channel takes its
    threshold from Parameters.ThresholdMicroAmps, settled at construction,
    and compares the current in microamps against it."""
    app = hazel_with_secondary_pump_on_a_ct(tmp_path, {"ThresholdMicroAmps": 20000})
    actor = app.get_communicator_as_type(CoreNodeNames.derived_generator, DerivedGenerator)
    dc = actor.layout.derived_channels[HCN.secondary_pump_running]
    assert actor.running_threshold[dc.Name] == 20000
    sent: list[SingleReading] = []
    monkeypatch.setattr(actor, "_send_to", lambda dst, msg: sent.append(msg))

    def ct_micro_amps(value: int) -> SingleReading:
        return SingleReading(
            ChannelName="secondary-pump-ct-fundamental", Value=value,
            ScadaReadTimeUnixMs=int(time.time() * 1000),
        )

    # elm's secondary pump on 2026-12-28: 1 to 2 mA off, 43 mA running
    actor.handle_circulator_running(dc, ct_micro_amps(1570))
    actor.handle_circulator_running(dc, ct_micro_amps(43259))
    actor.handle_circulator_running(dc, ct_micro_amps(20000))
    assert [r.Value for r in sent] == [0, 1, 0]


def test_circulator_running_over_a_ct_refuses_a_watt_threshold(tmp_path: Path) -> None:
    """ThresholdW over a current input is the wrong unit: the layout fails to
    load rather than reading microamps as watts."""
    with pytest.raises(Exception, match="Parameters.ThresholdMicroAmps is missing"):
        hazel_with_secondary_pump_on_a_ct(tmp_path, {"ThresholdW": 4})
