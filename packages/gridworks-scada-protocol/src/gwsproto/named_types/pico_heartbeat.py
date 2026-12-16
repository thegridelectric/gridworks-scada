from typing import Literal, Optional

from pydantic import StrictInt

from gwsproto.enums import PicoResetCause
from gwsproto.property_format import NonNegativeInt
from gwsproto.type_helpers.gwsproto_sema_type import GwsprotoSemaType


class PicoHeartbeat(GwsprotoSemaType):
    """Sema: https://schemas.electricity.works/types/pico.heartbeat/001"""

    HwUid: str
    UptimeS: NonNegativeInt
    ResetCause: PicoResetCause
    RssiDbm: Optional[StrictInt] = None
    TypeName: Literal["pico.heartbeat"] = "pico.heartbeat"
    Version: Literal["001"] = "001"

