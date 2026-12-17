from typing import Literal

from pydantic import PositiveInt, model_validator
from typing_extensions import Self

from gwsproto.named_types.i2c_reg_address import I2cRegAddress
from gwsproto.property_format import NonNegativeInt, PascalCase, SpaceheatName, UUID4Str
from gwsproto.type_helpers.gwsproto_sema_type import GwsprotoSemaType

BURST_BOUND_US = 250_000


class I2cReadBurst(GwsprotoSemaType):
    """Sema: https://schemas.electricity.works/types/i2c.read.burst/000"""

    Bus: SpaceheatName
    Address: I2cRegAddress
    NumBytes: PositiveInt
    Count: PositiveInt
    IntervalUs: PositiveInt
    MuxName: PascalCase | None = None
    MuxChannel: NonNegativeInt | None = None
    TriggerId: UUID4Str
    TypeName: Literal["i2c.read.burst"] = "i2c.read.burst"
    Version: Literal["000"] = "000"

    @model_validator(mode="after")
    def check_axiom_1(self) -> Self:
        """Axiom 1: NumBytesRange. NumBytes SHALL be 1 or 2."""
        if self.NumBytes not in (1, 2):
            raise ValueError(
                f"Axiom 1 (NumBytesRange) failed: NumBytes {self.NumBytes} must be 1 or 2."
            )
        return self

    @model_validator(mode="after")
    def check_axiom_2(self) -> Self:
        """Axiom 2: MuxPairing. MuxName and MuxChannel SHALL be both present
        or both absent."""
        if (self.MuxName is None) != (self.MuxChannel is None):
            raise ValueError(
                "Axiom 2 (MuxPairing) failed: MuxName and MuxChannel must be "
                f"both present or both absent; got MuxName={self.MuxName!r}, "
                f"MuxChannel={self.MuxChannel!r}."
            )
        return self

    @model_validator(mode="after")
    def check_axiom_3(self) -> Self:
        """Axiom 3: BurstBound. Count times IntervalUs SHALL be at most 250000,
        so that the bus is held for no more than a quarter of a second."""
        if self.Count * self.IntervalUs > BURST_BOUND_US:
            raise ValueError(
                f"Axiom 3 (BurstBound) failed: Count {self.Count} times IntervalUs "
                f"{self.IntervalUs} is {self.Count * self.IntervalUs} us, over {BURST_BOUND_US}."
            )
        return self
