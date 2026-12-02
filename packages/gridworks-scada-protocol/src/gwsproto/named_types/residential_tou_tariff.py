from datetime import date, timedelta
from typing import List, Literal

from pydantic import ConfigDict, model_validator
from typing_extensions import Self

from gwsproto.enums import DayOfWeek, ElectricUtility, HolidayObservance, TouPeriod
from gwsproto.named_types.gregorian_holiday import GregorianHoliday
from gwsproto.named_types.tou_delivery_price import TouDeliveryPrice
from gwsproto.named_types.tou_period_schedule import TouPeriodSchedule
from gwsproto.named_types.tou_season import TouSeason
from gwsproto.named_types.tou_window import TouWindow
from gwsproto.property_format import HttpsUrl, IanaTimezoneStr, IsoDate, LeftRightDotStr
from gwsproto.type_helpers.gwsproto_sema_type import GwsprotoSemaType

LEAP_YEAR = 2024
# Enough consecutive years that every weekday falls on every month-day, in a
# leap year and a common year.
HOLIDAY_SAMPLE_YEARS = range(2000, 2028)


def month_day_in(month_day: str, year: int) -> date:
    month, day = (int(x) for x in month_day.split("-"))
    return date(year, month, day)


class ResidentialTouTariff(GwsprotoSemaType):
    """Sema: https://schemas.electricity.works/types/residential.tou.tariff/000"""

    Alias: LeftRightDotStr
    DisplayName: str
    Utility: ElectricUtility
    EffectiveDate: IsoDate
    SourceUrl: HttpsUrl
    TimezoneStr: IanaTimezoneStr
    Seasons: List[TouSeason]
    Periods: List[TouPeriodSchedule]
    DeliveryPrices: List[TouDeliveryPrice]
    Holidays: List[GregorianHoliday]
    HolidayObservance: HolidayObservance
    HolidayReadAs: DayOfWeek
    TypeName: Literal["residential.tou.tariff"] = "residential.tou.tariff"
    Version: Literal["000"] = "000"

    model_config = ConfigDict(use_enum_values=True)

    def windows(self, period: TouPeriod) -> List[TouWindow]:
        """The windows of the one Periods entry on `period`; none when the
        tariff has no entry for it."""
        return next((p.Windows for p in self.Periods if p.Period == period), [])

    @model_validator(mode="after")
    def check_axiom_1(self) -> Self:
        """
        Axiom 1: PerDayWindowNonOverlap.
        For each day of the week, the windows of all Periods entries whose
        Days include that day SHALL NOT overlap one another.
        """
        every = [w for p in self.Periods for w in p.Windows]
        for day in {d for w in every for d in w.Days}:
            todays = sorted((w for w in every if day in w.Days), key=lambda w: w.Start)
            for earlier, later in zip(todays, todays[1:]):
                if later.Start < earlier.End:
                    raise ValueError(
                        "Axiom 1 (PerDayWindowNonOverlap) failed: on "
                        f"{day} window {later.Start}-{later.End} overlaps "
                        f"{earlier.Start}-{earlier.End}."
                    )
        return self

    @model_validator(mode="after")
    def check_axiom_2(self) -> Self:
        """
        Axiom 2: OffPeakHasNoWindows.
        A Periods entry whose Period is OffPeak SHALL have no Windows.
        """
        for p in self.Periods:
            if p.Period == TouPeriod.OffPeak and p.Windows:
                raise ValueError(
                    "Axiom 2 (OffPeakHasNoWindows) failed: the OffPeak entry "
                    f"has {len(p.Windows)} window(s)."
                )
        return self

    @model_validator(mode="after")
    def check_axiom_3(self) -> Self:
        """
        Axiom 3: OnePeriodPerRung.
        No two Periods entries SHALL share a Period.
        """
        rungs = [p.Period for p in self.Periods]
        if len(rungs) != len(set(rungs)):
            raise ValueError(
                f"Axiom 3 (OnePeriodPerRung) failed: Periods repeats a rung in {rungs}."
            )
        return self

    @model_validator(mode="after")
    def check_axiom_4(self) -> Self:
        """
        Axiom 4: SeasonsCoverTheYear.
        On the 366-day calendar of a leap year, the Seasons SHALL tile the year:
        a. every day SHALL fall in some season;
        b. no day SHALL fall in two seasons.
        """
        first = date(LEAP_YEAR, 1, 1)
        cover: dict[date, int] = {}
        for season in self.Seasons:
            start = month_day_in(season.Start, LEAP_YEAR)
            end = month_day_in(season.End, LEAP_YEAR)
            d = start
            while True:
                cover[d] = cover.get(d, 0) + 1
                if d == end:
                    break
                d += timedelta(days=1)
                if d.year != LEAP_YEAR:
                    d = first
        for k in range(366):
            d = first + timedelta(days=k)
            n = cover.get(d, 0)
            if n == 0:
                raise ValueError(
                    f"Axiom 4 (SeasonsCoverTheYear) failed: a. {d:%m-%d} is in no season."
                )
            if n > 1:
                raise ValueError(
                    f"Axiom 4 (SeasonsCoverTheYear) failed: b. {d:%m-%d} is in {n} seasons."
                )
        return self

    @model_validator(mode="after")
    def check_axiom_5(self) -> Self:
        """
        Axiom 5: PricesComplete.
        a. For every Seasons entry and every Periods entry there SHALL be
        exactly one DeliveryPrices entry on that season Name and Period.
        b. No DeliveryPrices entry SHALL name a Season or Period outside them.
        """
        seasons = {s.Name for s in self.Seasons}
        rungs = {p.Period for p in self.Periods}
        keys = [(dp.Season, dp.Period) for dp in self.DeliveryPrices]
        for season in seasons:
            for rung in rungs:
                n = keys.count((season, rung))
                if n != 1:
                    raise ValueError(
                        "Axiom 5 (PricesComplete) failed: a. "
                        f"{n} DeliveryPrices entries for ({season}, {rung}), want 1."
                    )
        for season, rung in keys:
            if season not in seasons or rung not in rungs:
                raise ValueError(
                    "Axiom 5 (PricesComplete) failed: b. DeliveryPrices names "
                    f"({season}, {rung}), which is not a Seasons/Periods pair."
                )
        return self

    @model_validator(mode="after")
    def check_axiom_6(self) -> Self:
        """
        Axiom 6: NoDuplicateHolidays.
        No two Holidays SHALL resolve to the same date in any year, before the
        observance shift.
        """
        for year in HOLIDAY_SAMPLE_YEARS:
            seen: dict[date, str] = {}
            for h in self.Holidays:
                d = h.date_in(year)
                if d in seen:
                    raise ValueError(
                        "Axiom 6 (NoDuplicateHolidays) failed: "
                        f"{h.Name} and {seen[d]} both fall on {d}."
                    )
                seen[d] = h.Name
        return self

    @model_validator(mode="after")
    def check_axiom_7(self) -> Self:
        """
        Axiom 7: AliasNamesTheUtility.
        The first dotted segment of Alias SHALL equal Utility, lowercased.
        """
        head = self.Alias.split(".")[0]
        if head != str(self.Utility).lower():
            raise ValueError(
                "Axiom 7 (AliasNamesTheUtility) failed: Alias starts with "
                f"{head!r}, Utility is {self.Utility}."
            )
        return self
