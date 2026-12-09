from typing import Literal
from pydantic import StrictFloat, StrictInt, model_validator
from sema_snapshot.sema.base import SemaType
from sema_snapshot.sema.property_format import PositiveInt


class HeatingCurve(SemaType):
    """Sema: https://schemas.electricity.works/types/heating.curve/000"""

    baseline_alpha_times10: StrictInt
    baseline_beta_times100: StrictInt
    baseline_gamma_ex6: StrictInt
    alpha_ex6: StrictInt
    beta_ex6: StrictInt
    gamma_ex6: StrictInt
    delta_ex6: StrictInt
    epsilon_ex6: StrictInt
    zeta_ex6: StrictInt
    eta_ex6: StrictInt
    rho_times100: PositiveInt
    dd_room_temp_f: PositiveInt
    max_ewt_f: PositiveInt
    chc_delta_t_intercept_f: StrictFloat
    chc_delta_t_swt_coeff: StrictFloat
    chc_mass_flow_kg_h: PositiveInt
    type_name: Literal["heating.curve"] = "heating.curve"
    version: Literal["000"] = "000"

    @model_validator(mode="after")
    def check_axiom_1(self) -> "HeatingCurve":
        """
        Axiom 1: DeltaTRisesWithSwt
        ChcDeltaTSwtCoeff SHALL be greater than zero.
        """
        if self.chc_delta_t_swt_coeff <= 0:
            raise ValueError(
                "Axiom 1 (DeltaTRisesWithSwt) failed: ChcDeltaTSwtCoeff "
                f"must be greater than zero, got {self.chc_delta_t_swt_coeff}."
            )
        return self
