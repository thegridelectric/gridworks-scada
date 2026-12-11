import calendar
from datetime import date
from typing import Literal, Optional

from pydantic import ConfigDict, model_validator
from typing_extensions import Self

from gwsproto.enums import DayOfWeek
from gwsproto.property_format import MonthDay as MonthDayStr
from gwsproto.property_format import MonthNumber, MonthWeekdayOrdinal
from gwsproto.type_helpers.gwsproto_sema_type import GwsprotoSemaType

WEEKDAY_INDEX = {day: i for i, day in enumerate(DayOfWeek.values())}


class GregorianHoliday(GwsprotoSemaType):
    """Sema: https://schemas.electricity.works/types/gregorian.holiday/000"""

    Name: str
    MonthDay: Optional[MonthDayStr] = None
    Month: Optional[MonthNumber] = None
    Weekday: Optional[DayOfWeek] = None
    Ordinal: Optional[MonthWeekdayOrdinal] = None
    TypeName: Literal["gregorian.holiday"] = "gregorian.holiday"
    Version: Literal["000"] = "000"

    model_config = ConfigDict(use_enum_values=True)

    @model_validator(mode="after")
    def check_axiom_1(self) -> Self:
        """
        Axiom 1: OneRuleForm.
        a. Exactly one of the two rule forms SHALL be present: MonthDay, or
        the ordinal-weekday triple Month, Weekday and Ordinal.
        b. Month, Weekday and Ordinal SHALL be all present or all absent.
        """
        triple = [self.Month, self.Weekday, self.Ordinal]
        present = [x is not None for x in triple]
        if any(present) and not all(present):
            raise ValueError(
                "Axiom 1 (OneRuleForm) failed: b. Month, Weekday and Ordinal "
                f"must be all present or all absent, got {triple}."
            )
        if (self.MonthDay is None) == (not all(present)):
            raise ValueError(
                "Axiom 1 (OneRuleForm) failed: a. exactly one of MonthDay or "
                "the Month/Weekday/Ordinal triple must be present."
            )
        return self

    def date_in(self, year: int) -> date:
        """The day this rule names in `year`, before any observance shift.
        An Ordinal of 5 is the last occurrence of the weekday in the month."""
        if self.MonthDay is not None:
            month, day = (int(x) for x in self.MonthDay.split("-"))
            return date(year, month, min(day, calendar.monthrange(year, month)[1]))
        assert self.Month is not None and self.Weekday is not None and self.Ordinal is not None
        first = date(year, self.Month, 1)
        offset = (WEEKDAY_INDEX[self.Weekday] - first.weekday()) % 7
        days = [
            first.day + offset + 7 * k
            for k in range(5)
            if first.day + offset + 7 * k <= calendar.monthrange(year, self.Month)[1]
        ]
        return date(year, self.Month, days[min(self.Ordinal, len(days)) - 1])
