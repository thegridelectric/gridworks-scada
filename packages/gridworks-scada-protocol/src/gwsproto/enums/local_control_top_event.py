from enum import auto
from gwsproto.enums.gw_str_enum import SemaEnum


class LocalControlTopEvent(SemaEnum):

    SystemCold = auto()
    SystemColdNoBackup = auto()
    TopGoDormant = auto()
    TopWakeUp = auto()
    MissingData = auto()
    DataAvailable = auto()
    CriticalZonesAtSetpointOffpeak = auto()
    BackupFailed = auto()

    @classmethod
    def default(cls) -> "LocalControlTopEvent":
        return cls.TopGoDormant

    @classmethod
    def values(cls) -> list[str]:
        return [elt.value for elt in cls]

    @classmethod
    def enum_name(cls) -> str:
        return "gw1.local.control.top.event"

    @classmethod
    def enum_version(cls) -> str:
        return "000"