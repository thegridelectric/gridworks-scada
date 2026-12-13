from typing import Literal
from pydantic import model_validator
from sema_snapshot.sema.base import SemaType
from sema_snapshot.sema.property_format import NonNegativeInt
from sema_snapshot.sema.property_format import PascalCase
from sema_snapshot.sema.property_format import PositiveInt
from sema_snapshot.sema.property_format import SpaceheatName
from sema_snapshot.sema.property_format import UUID4Str
from sema_snapshot.sema.types.i2c_reg_address import I2cRegAddress


class I2cWriteReg(SemaType):
    """Sema: https://schemas.electricity.works/types/i2c.write.reg/001"""

    bus: SpaceheatName
    address: I2cRegAddress
    num_bytes: PositiveInt
    value: NonNegativeInt
    mux_name: PascalCase | None = None
    mux_channel: NonNegativeInt | None = None
    trigger_id: UUID4Str
    type_name: Literal["i2c.write.reg"] = "i2c.write.reg"
    version: Literal["001"] = "001"

    @model_validator(mode="after")
    def check_axiom_1(self) -> "I2cWriteReg":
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
    def check_axiom_2(self) -> "I2cWriteReg":
        """
        Axiom 2: ValueFitsNumBytes
        Value SHALL fit in NumBytes bytes — 0 ≤ Value ≤ 256^NumBytes − 1 (≤ 255 for one
        byte, ≤ 65535 for two).
        """
        if not (0 <= self.value <= (256**self.num_bytes) - 1):
            raise ValueError(
                f"Axiom 2 (ValueFitsNumBytes) failed: Value {self.value} does not fit "
                f"in NumBytes {self.num_bytes} byte(s)."
            )
        return self

    @model_validator(mode="after")
    def check_axiom_3(self) -> "I2cWriteReg":
        """
        Axiom 3: MuxPairing
        MuxName and MuxChannel SHALL be both present or both absent.
        """
        if (self.mux_name is None) != (self.mux_channel is None):
            raise ValueError(
                "Axiom 3 (MuxPairing) failed: MuxName and MuxChannel must be "
                f"both present or both absent; got MuxName={self.mux_name!r}, "
                f"MuxChannel={self.mux_channel!r}."
            )
        return self
