from enum import auto

from sema_snapshot.sema.enums.gw_str_enum import SemaEnum


class ElectricUtility(SemaEnum):
    """Sema: https://schemas.electricity.works/enums/electric.utility/000"""

    Unknown = auto()
    Versant = auto()

    @classmethod
    def default(cls) -> "ElectricUtility":
        return cls.Unknown

    @classmethod
    def values(cls) -> list[str]:
        return [elt.value for elt in cls]

    @classmethod
    def enum_name(cls) -> str:
        return "electric.utility"

    @classmethod
    def enum_version(cls) -> str:
        return "000"
