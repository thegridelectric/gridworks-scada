from enum import auto

from sema_snapshot.sema.enums.gw_str_enum import SemaEnum


class TouPeriod(SemaEnum):
    """Sema: https://schemas.electricity.works/enums/tou.period/000"""

    Unknown = auto()
    OffPeak = auto()
    Shoulder = auto()
    OnPeak = auto()

    @classmethod
    def default(cls) -> "TouPeriod":
        return cls.Unknown

    @classmethod
    def values(cls) -> list[str]:
        return [elt.value for elt in cls]

    @classmethod
    def enum_name(cls) -> str:
        return "tou.period"

    @classmethod
    def enum_version(cls) -> str:
        return "000"
