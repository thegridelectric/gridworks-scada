from typing import Literal
from pydantic import model_validator
from sema_snapshot.sema.base import SemaType
from sema_snapshot.sema.enums import DayOfWeek
from sema_snapshot.sema.property_format import MonthDay
from sema_snapshot.sema.property_format import MonthNumber
from sema_snapshot.sema.property_format import MonthWeekdayOrdinal


class GregorianHoliday(SemaType):
    """Sema: https://schemas.electricity.works/types/gregorian.holiday/000"""

    name: str
    month_day: MonthDay | None = None
    month: MonthNumber | None = None
    weekday: DayOfWeek | None = None
    ordinal: MonthWeekdayOrdinal | None = None
    type_name: Literal["gregorian.holiday"] = "gregorian.holiday"
    version: Literal["000"] = "000"

    @model_validator(mode="after")
    def check_axiom_1(self) -> "GregorianHoliday":
        """
        Axiom 1: OneRuleForm
        a. Exactly one of the two rule forms SHALL be present: MonthDay, or the
        ordinal-weekday triple Month, Weekday and Ordinal.
        b. Month, Weekday and Ordinal SHALL be all present or all absent.
        """
        triple = [self.month, self.weekday, self.ordinal]
        present = sum(field is not None for field in triple)
        if present not in (0, 3):
            raise ValueError(
                "Axiom 1 (OneRuleForm) clause b failed: Month, Weekday and "
                f"Ordinal SHALL be all present or all absent; {present} of 3 "
                f"present on {self.name!r}."
            )
        forms = (self.month_day is not None) + (present == 3)
        if forms != 1:
            raise ValueError(
                "Axiom 1 (OneRuleForm) clause a failed: exactly one of MonthDay "
                f"or the Month/Weekday/Ordinal triple SHALL be present; {forms} "
                f"present on {self.name!r}."
            )
        return self
