from typing import Literal
from sema_snapshot.sema.base import SemaType
from sema_snapshot.sema.enums import TouPeriod
from sema_snapshot.sema.types.tou_window import TouWindow


class TouPeriodSchedule(SemaType):
    """Sema: https://schemas.electricity.works/types/tou.period.schedule/000"""

    period: TouPeriod
    utility_label: str
    windows: list[TouWindow]
    type_name: Literal["tou.period.schedule"] = "tou.period.schedule"
    version: Literal["000"] = "000"
