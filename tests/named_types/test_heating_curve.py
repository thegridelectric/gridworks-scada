"""Tests heating.curve type, version 000"""

from gwsproto.named_types import HeatingCurve
from tests.named_types.sema_oracle import assert_refused


def curve() -> dict:
    return {
        "BaselineAlphaTimes10": 55,
        "BaselineBetaTimes100": -10,
        "BaselineGammaEx6": 0,
        "AlphaEx6": -490027,
        "BetaEx6": 26201,
        "GammaEx6": -892,
        "DeltaEx6": -570,
        "EpsilonEx6": 5847,
        "ZetaEx6": 293782,
        "EtaEx6": 535515,
        "RhoTimes100": 131,
        "DdRoomTempF": 65,
        "MaxEwtF": 170,
        "ChcDeltaTInterceptF": -24.56,
        "ChcDeltaTSwtCoeff": 0.305,
        "ChcMassFlowKgH": 511,
        "TypeName": "heating.curve",
        "Version": "000",
    }


def test_heating_curve_generated() -> None:
    d = curve()
    assert HeatingCurve.model_validate(d).model_dump(exclude_none=True) == d


def test_heating_curve_rho_is_positive() -> None:
    assert_refused(HeatingCurve, {**curve(), "RhoTimes100": 0}, match="RhoTimes100")


def test_heating_curve_mass_flow_is_positive() -> None:
    assert_refused(HeatingCurve, {**curve(), "ChcMassFlowKgH": 0}, match="ChcMassFlowKgH")


def test_heating_curve_axiom_1_delta_t_must_rise_with_swt() -> None:
    assert_refused(HeatingCurve, {**curve(), "ChcDeltaTSwtCoeff": 0.0}, match="Axiom 1")
    assert_refused(HeatingCurve, {**curve(), "ChcDeltaTSwtCoeff": -0.1}, match="Axiom 1")
