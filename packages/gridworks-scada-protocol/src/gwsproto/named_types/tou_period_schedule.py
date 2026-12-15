from typing import List, Literal

from pydantic import ConfigDict

from gwsproto.enums import TouPeriod
from gwsproto.named_types.tou_window import TouWindow
from gwsproto.type_helpers.gwsproto_sema_type import GwsprotoSemaType


class TouPeriodSchedule(GwsprotoSemaType):
    """Sema: https://schemas.electricity.works/types/tou.period.schedule/000"""

    Period: TouPeriod
    UtilityLabel: str
    Windows: List[TouWindow]
    TypeName: Literal["tou.period.schedule"] = "tou.period.schedule"
    Version: Literal["000"] = "000"

    model_config = ConfigDict(use_enum_values=True)
