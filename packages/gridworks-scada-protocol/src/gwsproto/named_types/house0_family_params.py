from typing import Literal, Optional

from pydantic import model_validator
from typing_extensions import Self

from gwsproto.enums import SeasonalStorageMode, SiegLoopStrategy
from gwsproto.type_helpers.gwsproto_sema_type import GwsprotoSemaType


class House0FamilyParams(GwsprotoSemaType):
    """Sema: https://schemas.electricity.works/types/gw.house0.family.params/000"""

    SiegLoopStrategy: SiegLoopStrategy
    KeepBufferFull: bool
    KeepBufferEmpty: Optional[bool] = None
    SeasonalStorageMode: SeasonalStorageMode
    TypeName: Literal["gw.house0.family.params"] = "gw.house0.family.params"
    Version: Literal["000"] = "000"

    @model_validator(mode="after")
    def check_axiom_1(self) -> Self:
        """
        Axiom 1: FullOrEmptyNotBoth.
        KeepBufferFull and KeepBufferEmpty SHALL NOT both be true.
        """
        if self.KeepBufferFull and self.KeepBufferEmpty:
            raise ValueError(
                "Axiom 1 (FullOrEmptyNotBoth) failed: KeepBufferFull and "
                "KeepBufferEmpty are both true"
            )
        return self
