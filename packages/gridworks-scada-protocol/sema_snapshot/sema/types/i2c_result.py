from typing import Literal
from pydantic import model_validator
from sema_snapshot.sema.base import SemaType
from sema_snapshot.sema.enums import I2cOperation
from sema_snapshot.sema.property_format import NonNegativeInt
from sema_snapshot.sema.property_format import SpaceheatName
from sema_snapshot.sema.property_format import UTCMilliseconds
from sema_snapshot.sema.property_format import UUID4Str


class I2cResult(SemaType):
    """Sema: https://schemas.electricity.works/types/i2c.result/002"""

    bus: SpaceheatName
    operation: I2cOperation
    value: NonNegativeInt | None = None
    bytes: list[NonNegativeInt] | None = None
    start_unix_ms: UTCMilliseconds | None = None
    offsets_us: list[NonNegativeInt] | None = None
    values: list[NonNegativeInt] | None = None
    success: bool
    error: str | None = None
    created_ms: UTCMilliseconds
    trigger_id: UUID4Str
    type_name: Literal["i2c.result"] = "i2c.result"
    version: Literal["002"] = "002"

    @model_validator(mode="after")
    def check_axiom_1(self) -> "I2cResult":
        """
        Axiom 1: ErrorIffFailure
        Error SHALL be present and non-blank if and only if Success is false.
        """
        has_error = self.error is not None and self.error.strip() != ""
        if self.success and has_error:
            raise ValueError(
                "Axiom 1 (ErrorIffFailure) failed: Success is true but Error is present."
            )
        if not self.success and not has_error:
            raise ValueError(
                "Axiom 1 (ErrorIffFailure) failed: Success is false but Error is missing or blank."
            )
        return self

    @model_validator(mode="after")
    def check_axiom_2(self) -> "I2cResult":
        """
        Axiom 2: BurstFields
        a. StartUnixMs, OffsetsUs and Values SHALL all be present if and only
        if Operation is ReadBurst and Success is true.
        b. OffsetsUs and Values SHALL have the same length.
        """
        burst_fields = (self.start_unix_ms, self.offsets_us, self.values)
        present = [f is not None for f in burst_fields]
        is_burst = str(self.operation) == "ReadBurst" and self.success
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
        if is_burst and len(self.offsets_us) != len(self.values):
            raise ValueError(
                f"Axiom 2 (BurstFields) clause b failed: OffsetsUs has {len(self.offsets_us)} "
                f"entries and Values has {len(self.values)}."
            )
        return self
