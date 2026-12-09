from typing import Literal

from pydantic import PositiveInt, StrictFloat, StrictInt, model_validator
from typing_extensions import Self

from gwsproto.type_helpers.gwsproto_sema_type import GwsprotoSemaType


class HeatingCurve(GwsprotoSemaType):
    """Sema: https://schemas.electricity.works/types/heating.curve/000"""

    BaselineAlphaTimes10: StrictInt
    BaselineBetaTimes100: StrictInt
    BaselineGammaEx6: StrictInt
    AlphaEx6: StrictInt
    BetaEx6: StrictInt
    GammaEx6: StrictInt
    DeltaEx6: StrictInt
    EpsilonEx6: StrictInt
    ZetaEx6: StrictInt
    EtaEx6: StrictInt
    RhoTimes100: PositiveInt
    DdRoomTempF: PositiveInt
    MaxEwtF: PositiveInt
    ChcDeltaTInterceptF: StrictFloat
    ChcDeltaTSwtCoeff: StrictFloat
    ChcMassFlowKgH: PositiveInt
    TypeName: Literal["heating.curve"] = "heating.curve"
    Version: Literal["000"] = "000"

    @model_validator(mode="after")
    def check_axiom_1(self) -> Self:
        """Axiom 1: DeltaTRisesWithSwt. ChcDeltaTSwtCoeff SHALL be greater than zero."""
        if self.ChcDeltaTSwtCoeff <= 0:
            raise ValueError(
                "Axiom 1 (DeltaTRisesWithSwt) failed: ChcDeltaTSwtCoeff "
                f"must be greater than zero, got {self.ChcDeltaTSwtCoeff}."
            )
        return self
