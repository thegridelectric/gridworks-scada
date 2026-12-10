"""Reading a residential.tou.tariff: which period a moment is in, and when the
next window of a period opens.

The hour starting at local wall-clock t is in the period whose window covers
t on the day t falls on, where a holiday takes the windows of HolidayReadAs,
and in OffPeak when none does. A holiday is a rule resolved in t's year and
shifted by HolidayObservance. Every reader of the tariff goes through here so
the scada has one answer to "is it on-peak".
"""
from datetime import date, datetime, time, timedelta
from typing import NamedTuple, Optional
from zoneinfo import ZoneInfo

from gwsproto.enums import DayOfWeek, HolidayObservance, TouPeriod
from gwsproto.named_types import ResidentialTouTariff, TouWindow

DAY_NAMES = DayOfWeek.values()
SATURDAY = DAY_NAMES.index("Saturday")
SUNDAY = DAY_NAMES.index("Sunday")
# How far ahead next_window looks for a window of a period: a week covers a
# tariff with windows on any day; a tariff with none for the period has none.
LOOKAHEAD_DAYS = 8


class Window(NamedTuple):
    """One occurrence of a tariff window, as aware datetimes in the tariff's zone."""

    start: datetime
    end: datetime


def observed(d: date, observance: str) -> date:
    """The date a holiday is billed on, after the tariff's weekend shift. An
    Unknown observance shifts nothing."""
    if observance == HolidayObservance.SundayToMonday and d.weekday() == SUNDAY:
        return d + timedelta(days=1)
    if observance == HolidayObservance.SaturdayToFridaySundayToMonday:
        if d.weekday() == SUNDAY:
            return d + timedelta(days=1)
        if d.weekday() == SATURDAY:
            return d - timedelta(days=1)
    return d


def holidays_in(tariff: ResidentialTouTariff, year: int) -> set[date]:
    """The dates `year` bills as holidays, after the observance shift."""
    return {observed(h.date_in(year), tariff.HolidayObservance) for h in tariff.Holidays}


def schedule_day(tariff: ResidentialTouTariff, d: date) -> str:
    """The day of the week whose windows apply on `d`: HolidayReadAs on a
    holiday. The observance shift can move a holiday across the year end (a
    Saturday New Year's Day billed on the Friday before), so the years on
    either side of `d` count too."""
    holidays = set().union(*(holidays_in(tariff, y) for y in (d.year - 1, d.year, d.year + 1)))
    if d in holidays:
        return str(tariff.HolidayReadAs)
    return DAY_NAMES[d.weekday()]


def in_tariff_zone(tariff: ResidentialTouTariff, at: datetime) -> datetime:
    return at.astimezone(ZoneInfo(tariff.TimezoneStr))


def covers(window: TouWindow, hh_mm: str) -> bool:
    """Start inclusive, End exclusive."""
    return window.Start <= hh_mm < window.End


def period_at(tariff: ResidentialTouTariff, at: datetime) -> str:
    """The period the moment `at` (aware) is billed in."""
    local = in_tariff_zone(tariff, at)
    day = schedule_day(tariff, local.date())
    hh_mm = local.strftime("%H:%M")
    for schedule in tariff.Periods:
        if any(day in w.Days and covers(w, hh_mm) for w in schedule.Windows):
            return str(schedule.Period)
    return TouPeriod.OffPeak


def in_period(tariff: ResidentialTouTariff, at: datetime, period: TouPeriod) -> bool:
    return period_at(tariff, at) == period


def in_period_clock_hours(tariff: ResidentialTouTariff, at: datetime, period: TouPeriod) -> bool:
    """Whether `at` falls in the clock hours of one of the period's windows,
    on any day of the week."""
    hh_mm = in_tariff_zone(tariff, at).strftime("%H:%M")
    return any(covers(w, hh_mm) for w in tariff.windows(period))


def window_on(tariff: ResidentialTouTariff, window: TouWindow, d: date) -> Window:
    zone = ZoneInfo(tariff.TimezoneStr)
    return Window(
        datetime.combine(d, time.fromisoformat(window.Start), tzinfo=zone),
        datetime.combine(d, time.fromisoformat(window.End), tzinfo=zone),
    )


def windows_on(tariff: ResidentialTouTariff, d: date, period: TouPeriod) -> list[Window]:
    """The period's windows on the date `d`, in order of opening; a holiday
    takes the windows of HolidayReadAs."""
    day = schedule_day(tariff, d)
    return sorted(
        (window_on(tariff, w, d) for w in tariff.windows(period) if day in w.Days),
        key=lambda w: w.start,
    )


def next_window(tariff: ResidentialTouTariff, at: datetime, period: TouPeriod) -> Optional[Window]:
    """The first window of `period` that opens after `at`, within the lookahead;
    None when the tariff has no such window."""
    local = in_tariff_zone(tariff, at)
    for k in range(LOOKAHEAD_DAYS):
        for window in windows_on(tariff, local.date() + timedelta(days=k), period):
            if window.start > local:
                return window
    return None


def clock_windows_split(
    tariff: ResidentialTouTariff, at: datetime, period: TouPeriod
) -> tuple[list[TouWindow], list[TouWindow]]:
    """The period's windows, on any day of the week, split by `at`'s wall
    time: those whose End has passed, and those whose End has not."""
    hh_mm = in_tariff_zone(tariff, at).strftime("%H:%M")
    windows = tariff.windows(period)
    return [w for w in windows if w.End <= hh_mm], [w for w in windows if w.End > hh_mm]
