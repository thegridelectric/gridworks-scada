# Versioned Enum:
#  - additional values can be added over time.
#  - Sent as-is, not in hex symbol
from enum import auto

from gwsproto.enums.gw_str_enum import SemaEnum


class PicoResetCause(SemaEnum):
    """Sema: https://schemas.electricity.works/enums/pico.reset.cause/000"""

    Unknown = auto()
    PowerOn = auto()
    Watchdog = auto()
    SelfReset = auto()

    @classmethod
    def values(cls) -> list[str]:
        """
        Returns enum choices
        """
        return [elt.value for elt in cls]

    @classmethod
    def default(cls) -> "PicoResetCause":
        return cls.Unknown

    @classmethod
    def enum_name(cls) -> str:
        return "pico.reset.cause"

    @classmethod
    def enum_version(cls) -> str:
        return "000"
