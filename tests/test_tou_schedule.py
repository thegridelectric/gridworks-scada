"""Reading the Versant A-1 tariff: periods by day, holiday and season, and the
next on-peak window."""
import json
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import tou_schedule
from gwsproto.enums import HolidayObservance, TouPeriod
from gwsproto.named_types import ResidentialTouTariff

CONFIG = Path(__file__).parent / "config"
NY = ZoneInfo("America/New_York")


def versant(**changes) -> ResidentialTouTariff:
    d = json.loads((CONFIG / "gw.nolan.operational.params.json").read_text())["Tariff"]
    d.update(changes)
    return ResidentialTouTariff.model_validate(d)


def at(y: int, m: int, d: int, hh: int, mm: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=NY)


@pytest.mark.parametrize(
    "when, period",
    [
        (at(2026, 12, 1, 8), TouPeriod.OnPeak),  # Tuesday morning peak
        (at(2026, 12, 1, 12), TouPeriod.Shoulder),  # End is exclusive
        (at(2026, 12, 1, 16), TouPeriod.OnPeak),  # Start is inclusive
        (at(2026, 12, 1, 20), TouPeriod.OffPeak),
        (at(2026, 12, 5, 8), TouPeriod.Shoulder),  # Saturday
        (at(2026, 12, 5, 21), TouPeriod.OffPeak),
        (at(2026, 11, 26, 8), TouPeriod.Shoulder),  # Thanksgiving reads as Sunday
        (at(2026, 7, 4, 8), TouPeriod.Shoulder),  # Independence Day, a Saturday
    ],
)
def test_period_at(when: datetime, period: TouPeriod) -> None:
    assert tou_schedule.period_at(versant(), when) == period


def test_a_utc_moment_is_read_in_the_tariff_zone() -> None:
    utc = datetime(2026, 12, 1, 13, 0, tzinfo=ZoneInfo("UTC"))  # 08:00 in New York
    assert tou_schedule.in_period(versant(), utc, TouPeriod.OnPeak)


def test_clock_hours_ignore_the_day() -> None:
    assert tou_schedule.in_period_clock_hours(versant(), at(2026, 11, 26, 8), TouPeriod.OnPeak)
    assert not tou_schedule.in_period_clock_hours(versant(), at(2026, 11, 26, 13), TouPeriod.OnPeak)


def test_holidays_resolve_by_rule() -> None:
    days = tou_schedule.holidays_in(versant(), 2026)
    assert date(2026, 11, 26) in days  # fourth Thursday
    assert date(2026, 5, 25) in days  # last Monday, the fourth in 2026
    assert date(2027, 5, 31) in tou_schedule.holidays_in(versant(), 2027)  # the fifth
    assert date(2026, 1, 1) in days


@pytest.mark.parametrize(
    "observance, billed",
    [
        (HolidayObservance.NoShift, date(2027, 7, 4)),  # a Sunday
        (HolidayObservance.SundayToMonday, date(2027, 7, 5)),
        (HolidayObservance.SaturdayToFridaySundayToMonday, date(2027, 7, 5)),
        (HolidayObservance.Unknown, date(2027, 7, 4)),
    ],
)
def test_observance_shift(observance: HolidayObservance, billed: date) -> None:
    days = tou_schedule.holidays_in(versant(HolidayObservance=observance), 2027)
    assert billed in days


def test_saturday_shifts_to_friday() -> None:
    days = tou_schedule.holidays_in(
        versant(HolidayObservance=HolidayObservance.SaturdayToFridaySundayToMonday), 2026
    )
    assert date(2026, 7, 3) in days and date(2026, 7, 4) not in days


def test_a_holiday_shifted_across_the_year_end_is_read_as_one() -> None:
    """New Year's Day 2028 is a Saturday: under SaturdayToFridaySundayToMonday it
    is billed on Friday 2027-12-31, a date the 2027 holiday set alone misses."""
    shifting = versant(HolidayObservance=HolidayObservance.SaturdayToFridaySundayToMonday)
    assert tou_schedule.period_at(shifting, at(2027, 12, 31, 8)) == TouPeriod.Shoulder
    assert tou_schedule.period_at(versant(), at(2027, 12, 31, 8)) == TouPeriod.OnPeak


def test_next_onpeak_window() -> None:
    t = versant()
    morning = tou_schedule.next_window(t, at(2026, 12, 1, 5, 30), TouPeriod.OnPeak)
    assert morning == (at(2026, 12, 1, 7), at(2026, 12, 1, 12))
    afternoon = tou_schedule.next_window(t, at(2026, 12, 1, 7), TouPeriod.OnPeak)
    assert afternoon == (at(2026, 12, 1, 16), at(2026, 12, 1, 20))
    over_the_weekend = tou_schedule.next_window(t, at(2026, 12, 4, 18), TouPeriod.OnPeak)
    assert over_the_weekend == (at(2026, 12, 7, 7), at(2026, 12, 7, 12))
    over_thanksgiving = tou_schedule.next_window(t, at(2026, 11, 25, 21), TouPeriod.OnPeak)
    assert over_thanksgiving == (at(2026, 11, 27, 7), at(2026, 11, 27, 12))


def test_windows_on_a_day() -> None:
    t = versant()
    tuesday = tou_schedule.windows_on(t, date(2026, 12, 1), TouPeriod.OnPeak)
    assert tuesday == [
        (at(2026, 12, 1, 7), at(2026, 12, 1, 12)),
        (at(2026, 12, 1, 16), at(2026, 12, 1, 20)),
    ]
    assert tou_schedule.windows_on(t, date(2026, 12, 5), TouPeriod.OnPeak) == []
    # Thanksgiving reads as Sunday: no on-peak window on a Thursday.
    assert tou_schedule.windows_on(t, date(2026, 11, 26), TouPeriod.OnPeak) == []


def test_clock_windows_split_by_wall_time() -> None:
    t = versant()
    ended, remaining = tou_schedule.clock_windows_split(t, at(2026, 12, 5, 13), TouPeriod.OnPeak)
    assert [w.Start for w in ended] == ["07:00"]
    assert [w.Start for w in remaining] == ["16:00"]
    # End is exclusive, so at 12:00 the morning window has ended.
    ended, _ = tou_schedule.clock_windows_split(t, at(2026, 12, 1, 12), TouPeriod.OnPeak)
    assert [w.Start for w in ended] == ["07:00"]
    ended, remaining = tou_schedule.clock_windows_split(t, at(2026, 12, 1, 21), TouPeriod.OnPeak)
    assert len(ended) == 2 and remaining == []
    ended, remaining = tou_schedule.clock_windows_split(t, at(2026, 12, 1, 3), TouPeriod.OnPeak)
    assert ended == [] and len(remaining) == 2


def test_no_window_for_a_period_the_tariff_lacks() -> None:
    assert tou_schedule.next_window(versant(), at(2026, 12, 1, 5), TouPeriod.Unknown) is None
