from typing import Literal
from sema_snapshot.sema.base import SemaType
from sema_snapshot.sema.property_format import MonthDay


class TouSeason(SemaType):
    """Sema: https://schemas.electricity.works/types/tou.season/000"""

    name: str
    start: MonthDay
    end: MonthDay
    type_name: Literal["tou.season"] = "tou.season"
    version: Literal["000"] = "000"
