from typing import Literal

from pydantic import model_validator
from typing_extensions import Self

from gwsproto.enums.i2c_operation import I2cOperation
from gwsproto.property_format import (
    NonNegativeInt,
    SpaceheatName,
    UTCMilliseconds,
    UUID4Str,
)
from gwsproto.type_helpers.gwsproto_sema_type import GwsprotoSemaType


class I2cResult(GwsprotoSemaType):
    """Sema: https://schemas.electricity.works/types/i2c.result/002"""

    Bus: SpaceheatName
    Operation: I2cOperation
    Value: NonNegativeInt | None = None
    Bytes: list[NonNegativeInt] | None = None
    StartUnixMs: UTCMilliseconds | None = None
    OffsetsUs: list[NonNegativeInt] | None = None
    Values: list[NonNegativeInt] | None = None
    Success: bool
    Error: str | None = None
    CreatedMs: UTCMilliseconds
    TriggerId: UUID4Str
    TypeName: Literal["i2c.result"] = "i2c.result"
    Version: Literal["002"] = "002"

    @model_validator(mode="after")
    def check_axiom_1(self) -> Self:
        """Axiom 1: ErrorIffFailure. Error SHALL be present and non-blank if and only
        if Success is false."""
        has_error = self.Error is not None and self.Error.strip() != ""
        if self.Success and has_error:
            raise ValueError(
                "Axiom 1 (ErrorIffFailure) failed: Success is true but Error is present."
            )
        if not self.Success and not has_error:
            raise ValueError(
                "Axiom 1 (ErrorIffFailure) failed: Success is false but Error is missing or blank."
            )
        return self

    @model_validator(mode="after")
    def check_axiom_2(self) -> Self:
        """Axiom 2: BurstFields. a. StartUnixMs, OffsetsUs and Values SHALL all
        be present if and only if Operation is ReadBurst and Success is true.
        b. OffsetsUs and Values SHALL have the same length."""
        present = [
            f is not None for f in (self.StartUnixMs, self.OffsetsUs, self.Values)
        ]
        is_burst = self.Operation == I2cOperation.ReadBurst and self.Success
        if is_burst and not all(present):
            raise ValueError(
                "Axiom 2 (BurstFields) clause a failed: a successful ReadBurst result "
                "must carry StartUnixMs, OffsetsUs and Values."
            )
        if not is_burst and any(present):
            raise ValueError(
                "Axiom 2 (BurstFields) clause a failed: StartUnixMs, OffsetsUs and Values "
                "are present only on a successful ReadBurst result."
            )
        if is_burst and len(self.OffsetsUs) != len(self.Values):
            raise ValueError(
                f"Axiom 2 (BurstFields) clause b failed: OffsetsUs has {len(self.OffsetsUs)} "
                f"entries and Values has {len(self.Values)}."
            )
        return self
