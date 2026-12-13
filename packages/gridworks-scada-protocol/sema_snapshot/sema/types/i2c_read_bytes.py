from typing import Literal
from pydantic import model_validator
from sema_snapshot.sema.base import SemaType
from sema_snapshot.sema.property_format import NonNegativeInt
from sema_snapshot.sema.property_format import PascalCase
from sema_snapshot.sema.property_format import PositiveInt
from sema_snapshot.sema.property_format import SpaceheatName
from sema_snapshot.sema.property_format import UUID4Str


class I2cReadBytes(SemaType):
    """Sema: https://schemas.electricity.works/types/i2c.read.bytes/000"""

    bus: SpaceheatName
    i2c_address: NonNegativeInt
    num_bytes: PositiveInt
    mux_name: PascalCase | None = None
    mux_channel: NonNegativeInt | None = None
    trigger_id: UUID4Str
    type_name: Literal["i2c.read.bytes"] = "i2c.read.bytes"
    version: Literal["000"] = "000"

    @model_validator(mode="after")
    def check_axiom_1(self) -> "I2cReadBytes":
        """
        Axiom 1: MuxPairing
        MuxName and MuxChannel SHALL be both present or both absent.
        """
        if (self.mux_name is None) != (self.mux_channel is None):
            raise ValueError(
                "Axiom 1 (MuxPairing) failed: MuxName and MuxChannel must be "
                f"both present or both absent; got MuxName={self.mux_name!r}, "
                f"MuxChannel={self.mux_channel!r}."
            )
        return self
