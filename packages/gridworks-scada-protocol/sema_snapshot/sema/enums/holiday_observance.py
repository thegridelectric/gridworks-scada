from enum import auto

from sema_snapshot.sema.enums.gw_str_enum import SemaEnum


class HolidayObservance(SemaEnum):
    """Sema: https://schemas.electricity.works/enums/holiday.observance/000"""

    Unknown = auto()
    NoShift = auto()
    SundayToMonday = auto()
    SaturdayToFridaySundayToMonday = auto()

    @classmethod
    def default(cls) -> "HolidayObservance":
        return cls.Unknown

    @classmethod
    def values(cls) -> list[str]:
        return [elt.value for elt in cls]

    @classmethod
    def enum_name(cls) -> str:
        return "holiday.observance"

    @classmethod
    def enum_version(cls) -> str:
        return "000"
