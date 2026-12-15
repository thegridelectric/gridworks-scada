from typing import Literal

from gwsproto.property_format import MonthDay
from gwsproto.type_helpers.gwsproto_sema_type import GwsprotoSemaType


class TouSeason(GwsprotoSemaType):
    """Sema: https://schemas.electricity.works/types/tou.season/000"""

    Name: str
    Start: MonthDay
    End: MonthDay
    TypeName: Literal["tou.season"] = "tou.season"
    Version: Literal["000"] = "000"
