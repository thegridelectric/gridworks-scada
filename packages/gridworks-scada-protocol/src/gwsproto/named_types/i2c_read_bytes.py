from typing import Literal

from pydantic import PositiveInt, model_validator
from typing_extensions import Self

from gwsproto.property_format import NonNegativeInt, PascalCase, SpaceheatName, UUID4Str
from gwsproto.type_helpers.gwsproto_sema_type import GwsprotoSemaType


class I2cReadBytes(GwsprotoSemaType):
    """Sema: https://schemas.electricity.works/types/i2c.read.bytes/000"""

    Bus: SpaceheatName
    I2cAddress: NonNegativeInt
    NumBytes: PositiveInt
    MuxName: PascalCase | None = None
    MuxChannel: NonNegativeInt | None = None
    TriggerId: UUID4Str
    TypeName: Literal["i2c.read.bytes"] = "i2c.read.bytes"
    Version: Literal["000"] = "000"

    @model_validator(mode="after")
    def check_axiom_1(self) -> Self:
        """Axiom 1: MuxPairing. MuxName and MuxChannel SHALL be both present
        or both absent."""
        if (self.MuxName is None) != (self.MuxChannel is None):
            raise ValueError(
                "Axiom 1 (MuxPairing) failed: MuxName and MuxChannel must be "
                f"both present or both absent; got MuxName={self.MuxName!r}, "
                f"MuxChannel={self.MuxChannel!r}."
            )
        return self
