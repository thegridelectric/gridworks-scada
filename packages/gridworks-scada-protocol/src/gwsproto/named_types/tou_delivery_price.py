from typing import Literal

from pydantic import ConfigDict, PositiveFloat

from gwsproto.enums import TouPeriod
from gwsproto.type_helpers.gwsproto_sema_type import GwsprotoSemaType


class TouDeliveryPrice(GwsprotoSemaType):
    """Sema: https://schemas.electricity.works/types/tou.delivery.price/000"""

    Season: str
    Period: TouPeriod
    UsdPerMwh: PositiveFloat
    TypeName: Literal["tou.delivery.price"] = "tou.delivery.price"
    Version: Literal["000"] = "000"

    model_config = ConfigDict(use_enum_values=True)
