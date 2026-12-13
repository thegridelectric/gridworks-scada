from typing import Literal
from pydantic import model_validator
from sema_snapshot.sema.base import SemaType
from sema_snapshot.sema.property_format import NonNegativeInt
from sema_snapshot.sema.property_format import PascalCase
from sema_snapshot.sema.property_format import PositiveInt
from sema_snapshot.sema.property_format import SpaceheatName
from sema_snapshot.sema.property_format import UUID4Str
from sema_snapshot.sema.types.i2c_reg_address import I2cRegAddress


class I2cReadBurst(SemaType):
    """Sema: https://schemas.electricity.works/types/i2c.read.burst/000"""

    bus: SpaceheatName
    address: I2cRegAddress
    num_bytes: PositiveInt
    count: PositiveInt
    interval_us: PositiveInt
    mux_name: PascalCase | None = None
    mux_channel: NonNegativeInt | None = None
    trigger_id: UUID4Str
    type_name: Literal["i2c.read.burst"] = "i2c.read.burst"
    version: Literal["000"] = "000"

    @model_validator(mode="after")
    def check_axiom_1(self) -> "I2cReadBurst":
        """
        Axiom 1: NumBytesRange
        NumBytes SHALL be 1 or 2.
        """
        if self.num_bytes not in (1, 2):
            raise ValueError(
                f"Axiom 1 (NumBytesRange) failed: NumBytes {self.num_bytes} must be 1 or 2."
            )
        return self

    @model_validator(mode="after")
    def check_axiom_2(self) -> "I2cReadBurst":
        """
        Axiom 2: MuxPairing
        MuxName and MuxChannel SHALL be both present or both absent.
        """
        if (self.mux_name is None) != (self.mux_channel is None):
            raise ValueError(
                "Axiom 2 (MuxPairing) failed: MuxName and MuxChannel must be "
                f"both present or both absent; got MuxName={self.mux_name!r}, "
                f"MuxChannel={self.mux_channel!r}."
            )
        return self

    @model_validator(mode="after")
    def check_axiom_3(self) -> "I2cReadBurst":
        """
        Axiom 3: BurstBound
        Count times IntervalUs SHALL be at most 250000, so that the bus is
        held for no more than a quarter of a second.
        """
        if self.count * self.interval_us > 250000:
            raise ValueError(
                f"Axiom 3 (BurstBound) failed: Count {self.count} times IntervalUs "
                f"{self.interval_us} is {self.count * self.interval_us} us, over 250000."
            )
        return self
