from typing import Literal
from pydantic import model_validator
from sema_snapshot.sema.base import SemaType
from sema_snapshot.sema.enums import DayOfWeek
from sema_snapshot.sema.enums import ElectricUtility
from sema_snapshot.sema.enums import HolidayObservance
from sema_snapshot.sema.enums import TouPeriod
from sema_snapshot.sema.property_format import HttpsUrl
from sema_snapshot.sema.property_format import IanaTimezoneStr
from sema_snapshot.sema.property_format import IsoDate
from sema_snapshot.sema.property_format import LeftRightDot
from sema_snapshot.sema.types.gregorian_holiday import GregorianHoliday
from sema_snapshot.sema.types.tou_delivery_price import TouDeliveryPrice
from sema_snapshot.sema.types.tou_period_schedule import TouPeriodSchedule
from sema_snapshot.sema.types.tou_season import TouSeason


class ResidentialTouTariff(SemaType):
    """Sema: https://schemas.electricity.works/types/residential.tou.tariff/000"""

    alias: LeftRightDot
    display_name: str
    utility: ElectricUtility
    effective_date: IsoDate
    source_url: HttpsUrl
    timezone_str: IanaTimezoneStr
    seasons: list[TouSeason]
    periods: list[TouPeriodSchedule]
    delivery_prices: list[TouDeliveryPrice]
    holidays: list[GregorianHoliday]
    holiday_observance: HolidayObservance
    holiday_read_as: DayOfWeek
    type_name: Literal["residential.tou.tariff"] = "residential.tou.tariff"
    version: Literal["000"] = "000"

    @model_validator(mode="after")
    def check_axiom_1(self) -> "ResidentialTouTariff":
        """
        Axiom 1: PerDayWindowNonOverlap
        For each day of the week, the windows of all Periods entries whose Days
        include that day SHALL NOT overlap one another.
        """
        windows = [(s.period, w) for s in self.periods for w in s.windows]
        days = {day for _, w in windows for day in w.days}
        for day in days:
            todays = sorted(
                ((p, w) for p, w in windows if day in w.days),
                key=lambda pw: pw[1].start,
            )
            for (earlier_p, earlier), (later_p, later) in zip(todays, todays[1:]):
                if later.start < earlier.end:
                    raise ValueError(
                        "Axiom 1 (PerDayWindowNonOverlap) failed: on "
                        f"{day} the {later_p} window {later.start}-{later.end} "
                        f"overlaps the {earlier_p} window "
                        f"{earlier.start}-{earlier.end}."
                    )
        return self

    @model_validator(mode="after")
    def check_axiom_2(self) -> "ResidentialTouTariff":
        """
        Axiom 2: OffPeakHasNoWindows
        A Periods entry whose Period is OffPeak SHALL have no Windows: off-peak is
        every hour no other rung's window covers.
        """
        for schedule in self.periods:
            if schedule.period == TouPeriod.OffPeak and schedule.windows:
                raise ValueError(
                    "Axiom 2 (OffPeakHasNoWindows) failed: the OffPeak entry has "
                    f"{len(schedule.windows)} window(s); off-peak is every hour no "
                    "other rung's window covers."
                )
        return self

    @model_validator(mode="after")
    def check_axiom_3(self) -> "ResidentialTouTariff":
        """
        Axiom 3: OnePeriodPerRung
        No two Periods entries SHALL share a Period.
        """
        seen: set[str] = set()
        for schedule in self.periods:
            rung = str(schedule.period)
            if rung in seen:
                raise ValueError(
                    f"Axiom 3 (OnePeriodPerRung) failed: Periods has two {rung} "
                    "entries."
                )
            seen.add(rung)
        return self

    @model_validator(mode="after")
    def check_axiom_4(self) -> "ResidentialTouTariff":
        """
        Axiom 4: SeasonsCoverTheYear
        On the 366-day calendar of a leap year, the Seasons SHALL tile the year:
        a. every day SHALL fall in some season;
        b. no day SHALL fall in two seasons.
        """
        from collections import Counter  # local: axiom bodies take no module imports
        from datetime import date, timedelta

        def day_of_year(month_day: str) -> int:
            month, day = (int(part) for part in month_day.split("-"))
            try:
                return date(2024, month, day).timetuple().tm_yday
            except ValueError:
                raise ValueError(
                    f"Axiom 4 (SeasonsCoverTheYear) failed: {month_day!r} is not "
                    "a day of the year."
                ) from None

        def month_day(day_of_year: int) -> str:
            return (date(2024, 1, 1) + timedelta(days=day_of_year - 1)).strftime(
                "%m-%d"
            )

        covered: Counter[int] = Counter()
        for season in self.seasons:
            start, end = day_of_year(season.start), day_of_year(season.end)
            days = (
                range(start, end + 1)
                if start <= end
                else [*range(start, 367), *range(1, end + 1)]
            )
            covered.update(days)
        gaps = [d for d in range(1, 367) if covered[d] == 0]
        if gaps:
            raise ValueError(
                "Axiom 4 (SeasonsCoverTheYear) clause a failed: no season covers "
                f"{month_day(gaps[0])}"
                + (f" and {len(gaps) - 1} more day(s)." if len(gaps) > 1 else ".")
            )
        overlaps = [d for d in range(1, 367) if covered[d] > 1]
        if overlaps:
            raise ValueError(
                "Axiom 4 (SeasonsCoverTheYear) clause b failed: two seasons cover "
                f"{month_day(overlaps[0])}"
                + (
                    f" and {len(overlaps) - 1} more day(s)."
                    if len(overlaps) > 1
                    else "."
                )
            )
        return self

    @model_validator(mode="after")
    def check_axiom_5(self) -> "ResidentialTouTariff":
        """
        Axiom 5: PricesComplete
        a. For every Seasons entry and every Periods entry there SHALL be exactly
        one DeliveryPrices entry whose Season is the season's Name and whose Period
        is the entry's Period.
        b. No DeliveryPrices entry SHALL name a Season that is not a Seasons entry's
        Name or a Period that is not a Periods entry's Period.
        """
        from collections import Counter  # local: axiom bodies take no module imports

        wanted = {
            (season.name, str(schedule.period))
            for season in self.seasons
            for schedule in self.periods
        }
        have = Counter(
            (price.season, str(price.period)) for price in self.delivery_prices
        )
        stray = sorted(key for key in have if key not in wanted)
        if stray:
            season, period = stray[0]
            raise ValueError(
                "Axiom 5 (PricesComplete) clause b failed: a DeliveryPrices entry "
                f"names season {season!r} and period {period}, which the tariff "
                "does not list together."
            )
        off = sorted(key for key in wanted if have[key] != 1)
        if off:
            season, period = off[0]
            raise ValueError(
                "Axiom 5 (PricesComplete) clause a failed: season {!r} and period "
                "{} have {} DeliveryPrices entries; exactly one is required.".format(
                    season, period, have[off[0]]
                )
            )
        return self

    @model_validator(mode="after")
    def check_axiom_6(self) -> "ResidentialTouTariff":
        """
        Axiom 6: NoDuplicateHolidays
        No two Holidays SHALL resolve to the same date in any year, before the
        observance shift.
        """
        import calendar  # local: axiom bodies take no module imports
        from datetime import date

        weekdays = list(DayOfWeek)

        def resolve(holiday: GregorianHoliday, year: int) -> date | None:
            if holiday.month_day is not None:
                month, day = (int(part) for part in holiday.month_day.split("-"))
                try:
                    return date(year, month, day)
                except ValueError:
                    return None
            if (
                holiday.month is None
                or holiday.weekday is None
                or holiday.ordinal is None
            ):
                return None
            first = date(year, holiday.month, 1)
            day = 1 + (weekdays.index(holiday.weekday) - first.weekday()) % 7
            if holiday.ordinal == 5:
                last = calendar.monthrange(year, holiday.month)[1]
                while day + 7 <= last:
                    day += 7
            else:
                day += 7 * (holiday.ordinal - 1)
            return date(year, holiday.month, day)

        # 28 years cover every pairing of leap year and weekday the Gregorian
        # calendar produces between century ends.
        for year in range(2024, 2052):
            seen: dict[date, str] = {}
            for holiday in self.holidays:
                resolved = resolve(holiday, year)
                if resolved is None:
                    continue
                if resolved in seen:
                    raise ValueError(
                        "Axiom 6 (NoDuplicateHolidays) failed: "
                        f"{holiday.name!r} and {seen[resolved]!r} both fall on "
                        f"{resolved.isoformat()}."
                    )
                seen[resolved] = holiday.name
        return self

    @model_validator(mode="after")
    def check_axiom_7(self) -> "ResidentialTouTariff":
        """
        Axiom 7: AliasNamesTheUtility
        The first dotted segment of Alias SHALL equal Utility, lowercased.
        """
        first = self.alias.split(".")[0]
        if first != str(self.utility).lower():
            raise ValueError(
                "Axiom 7 (AliasNamesTheUtility) failed: Alias starts with "
                f"{first!r} but Utility is {self.utility}."
            )
        return self
