from typing import Annotated, List, Literal, Union

from pydantic import Field, NonNegativeInt, PositiveFloat, PositiveInt, model_validator
from typing_extensions import Self

from gwsproto.enums import MarketProductName, ServiceMode, SiegLoopStrategy, StandbyPosture
from gwsproto.named_types.capture_tuning import CaptureTuning
from gwsproto.named_types.cop_curve import CopCurve
from gwsproto.named_types.dispatch_hold import DispatchHold
from gwsproto.named_types.flo_tuning_alice import FloTuningAlice
from gwsproto.named_types.flo_tuning_bruce import FloTuningBruce
from gwsproto.named_types.heating_curve import HeatingCurve
from gwsproto.named_types.house0_family_params import House0FamilyParams
from gwsproto.named_types.house0_no_sieg_family_params import House0NoSiegFamilyParams
from gwsproto.named_types.nolan_family_params import NolanFamilyParams
from gwsproto.named_types.residential_tou_tariff import ResidentialTouTariff
from gwsproto.named_types.zero_ten_power_on import ZeroTenPowerOn
from gwsproto.property_format import LeftRightDotStr, SpaceheatName
from gwsproto.type_helpers.gwsproto_sema_type import GwsprotoSemaType


class OperationalParams(GwsprotoSemaType):
    """Sema: https://schemas.electricity.works/types/gw.operational.params/000"""

    ScadaAlias: LeftRightDotStr
    FamilyParams: Annotated[
        Union[House0FamilyParams, House0NoSiegFamilyParams, NolanFamilyParams],
        Field(discriminator="TypeName"),
    ]
    CaptureTuningList: List[CaptureTuning]
    ZeroTenPowerOnList: List[ZeroTenPowerOn]
    Standby: bool
    StandbyPosture: StandbyPosture
    EnergizedStandbyRelays: List[SpaceheatName]
    ServiceMode: ServiceMode
    DispatchHold: DispatchHold
    CopCurve: CopCurve
    HeatingCurve: HeatingCurve
    HpTurnOnMinutes: PositiveInt
    HpMaxKwEl: PositiveFloat
    LoadOverestimationPercent: NonNegativeInt
    UsesBackupWhenCold: bool
    HorizonHours: PositiveInt
    MarketMakerAlias: LeftRightDotStr
    MarketProductName: MarketProductName
    FloTuning: Annotated[
        Union[FloTuningAlice, FloTuningBruce],
        Field(discriminator="TypeName"),
    ]
    WeatherBundleName: LeftRightDotStr
    Tariff: ResidentialTouTariff
    TypeName: Literal["gw.operational.params"] = "gw.operational.params"
    Version: Literal["000"] = "000"

    @model_validator(mode="after")
    def check_axiom_1(self) -> Self:
        """
        Axiom 1: CaptureTuningChannelUniqueness.
        ChannelName is unique across the CaptureTuningList.
        """
        channel_names = [ct.ChannelName for ct in self.CaptureTuningList]
        if len(channel_names) != len(set(channel_names)):
            duplicates = sorted(
                {n for n in channel_names if channel_names.count(n) > 1}
            )
            raise ValueError(
                "Axiom 1 (CaptureTuningChannelUniqueness) failed: ChannelName must be "
                f"unique across CaptureTuningList; duplicates: {duplicates}"
            )
        return self

    @model_validator(mode="after")
    def check_axiom_2(self) -> Self:
        """
        Axiom 2: ZeroTenPowerOnNodeUniqueness.
        NodeName SHALL be unique across ZeroTenPowerOnList.
        """
        names = [z.NodeName for z in self.ZeroTenPowerOnList]
        if len(names) != len(set(names)):
            duplicates = sorted({n for n in names if names.count(n) > 1})
            raise ValueError(
                "Axiom 2 (ZeroTenPowerOnNodeUniqueness) failed: NodeName must be "
                f"unique across ZeroTenPowerOnList; duplicates: {duplicates}"
            )
        return self

    @model_validator(mode="after")
    def check_axiom_3(self) -> Self:
        """
        Axiom 3: StandbyImpliesOperatorHold.
        If Standby is true, DispatchHold.OperatorHold SHALL be true.
        """
        if self.Standby and not self.DispatchHold.OperatorHold:
            raise ValueError(
                "Axiom 3 (StandbyImpliesOperatorHold) failed: Standby requires "
                "DispatchHold.OperatorHold true"
            )
        return self

    @model_validator(mode="after")
    def check_axiom_4(self) -> Self:
        """
        Axiom 4: PostureRelaysPerFamily.
        StandbyPosture fixes EnergizedStandbyRelays for the family named by
        FamilyParams.TypeName: MonitorOnly means an empty list; House0 and
        House0NoSieg NoHeatingOrCooling means exactly hp-failsafe-relay and
        aquastat-ctrl-relay; Nolan NoHeatingOrCooling means an empty list.
        """
        if self.StandbyPosture is StandbyPosture.MonitorOnly:
            expected: List[str] = []
        elif isinstance(self.FamilyParams, (House0FamilyParams, House0NoSiegFamilyParams)):
            expected = ["hp-failsafe-relay", "aquastat-ctrl-relay"]
        else:
            expected = []
        if sorted(self.EnergizedStandbyRelays) != sorted(expected):
            raise ValueError(
                "Axiom 4 (PostureRelaysPerFamily) failed: posture "
                f"{self.StandbyPosture} on {self.FamilyParams.TypeName} requires "
                f"EnergizedStandbyRelays {expected}; got {self.EnergizedStandbyRelays}"
            )
        return self

    @model_validator(mode="after")
    def check_axiom_5(self) -> Self:
        """
        Axiom 5: StandbyHoldsFullSend.
        If Standby is true and FamilyParams.TypeName is
        gw.house0.family.params, FamilyParams.SiegLoopStrategy SHALL be
        HoldFullSend.
        """
        if (
            self.Standby
            and isinstance(self.FamilyParams, House0FamilyParams)
            and self.FamilyParams.SiegLoopStrategy is not SiegLoopStrategy.HoldFullSend
        ):
            raise ValueError(
                "Axiom 5 (StandbyHoldsFullSend) failed: Standby on a House0 family "
                "requires SiegLoopStrategy HoldFullSend; got "
                f"{self.FamilyParams.SiegLoopStrategy}"
            )
        return self

    @model_validator(mode="after")
    def check_axiom_6(self) -> Self:
        """
        Axiom 6: AliceHoldsDispatch.
        If FloTuning.TypeName is flo.tuning.alice, DispatchHold.OperatorHold
        SHALL be true.
        """
        if isinstance(self.FloTuning, FloTuningAlice) and not self.DispatchHold.OperatorHold:
            raise ValueError(
                "Axiom 6 (AliceHoldsDispatch) failed: flo.tuning.alice requires "
                "DispatchHold.OperatorHold true"
            )
        return self

    @model_validator(mode="after")
    def check_axiom_7(self) -> Self:
        """
        Axiom 7: FloTuningAdmitsFamily.
        A FLO is a model of the plant as operated, so FloTuning SHALL be
        admissible for FamilyParams:
        a. If FloTuning.TypeName is flo.tuning.bruce and FamilyParams.TypeName
           is gw.house0.family.params, FamilyParams.SiegLoopStrategy SHALL NOT
           be LwtControl.
        """
        if (
            isinstance(self.FloTuning, FloTuningBruce)
            and isinstance(self.FamilyParams, House0FamilyParams)
            and self.FamilyParams.SiegLoopStrategy is SiegLoopStrategy.LwtControl
        ):
            raise ValueError(
                "Axiom 7 (FloTuningAdmitsFamily) clause a failed: flo.tuning.bruce "
                "on a House0 family excludes SiegLoopStrategy LwtControl"
            )
        return self
