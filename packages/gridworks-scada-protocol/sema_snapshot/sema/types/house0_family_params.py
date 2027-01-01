from typing import Literal
from pydantic import model_validator
from sema_snapshot.sema.base import SemaType
from sema_snapshot.sema.enums import SeasonalStorageMode
from sema_snapshot.sema.enums import SiegLoopStrategy


class House0FamilyParams(SemaType):
    """Sema: https://schemas.electricity.works/types/gw.house0.family.params/000"""

    sieg_loop_strategy: SiegLoopStrategy
    keep_buffer_full: bool
    keep_buffer_empty: bool | None = None
    seasonal_storage_mode: SeasonalStorageMode
    type_name: Literal["gw.house0.family.params"] = "gw.house0.family.params"
    version: Literal["000"] = "000"

    @model_validator(mode="after")
    def check_axiom_1(self) -> "House0FamilyParams":
        """
        Axiom 1: FullOrEmptyNotBoth
        KeepBufferFull and KeepBufferEmpty SHALL NOT both be true.
        """
        if self.keep_buffer_full and self.keep_buffer_empty:
            raise ValueError(
                "Axiom 1 (FullOrEmptyNotBoth) failed: KeepBufferFull and "
                "KeepBufferEmpty are both true"
            )
        return self
