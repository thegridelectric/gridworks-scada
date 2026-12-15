from typing import Literal
from sema_snapshot.sema.base import SemaType
from sema_snapshot.sema.enums import TouPeriod
from sema_snapshot.sema.property_format import PositiveFloat


class TouDeliveryPrice(SemaType):
    """Sema: https://schemas.electricity.works/types/tou.delivery.price/000"""

    season: str
    period: TouPeriod
    usd_per_mwh: PositiveFloat
    type_name: Literal["tou.delivery.price"] = "tou.delivery.price"
    version: Literal["000"] = "000"
