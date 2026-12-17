from typing import Literal, Optional

from pydantic import ConfigDict, PositiveFloat, PositiveInt, StrictInt, model_validator
from typing_extensions import Self

from gwsproto.enums import PicoBoardVariant
# Aliased: the optional field of the same name would shadow each.
from gwsproto.enums import GpmFromHzMethod as GpmFromHzMethodEnum
from gwsproto.enums import HzCalcMethod as HzCalcMethodEnum
from gwsproto.enums import TempCalcMethod as TempCalcMethodEnum
from gwsproto.type_helpers.component_base import DeviceComponentBase
from gwsproto.property_format import (
    PascalCase,
    SpaceheatName,
)


class PicoBtuMeterComponentGt(DeviceComponentBase):
    """
    Sema: https://schemas.electricity.works/types/pico.btu.meter.component.gt/001
    """

    SerialNumber: str
    ReadFlow: bool
    ReadTemps: bool
    ReadCt: bool
    FlowChannelName: Optional[SpaceheatName] = None
    HotChannelName: Optional[SpaceheatName] = None
    ColdChannelName: Optional[SpaceheatName] = None
    CtFundamentalChannelName: Optional[SpaceheatName] = None
    CtPlainChannelName: Optional[SpaceheatName] = None
    CtDeviceType: Optional[PascalCase] = None
    MainsHz: Optional[PositiveInt] = None
    CtRatio: Optional[PositiveInt] = None
    CtPrimaryTurns: Optional[PositiveInt] = None
    CtBurdenOhms: Optional[PositiveInt] = None
    CtGainX1000: Optional[PositiveInt] = None
    SendHz: Optional[bool] = None
    FlowMeterType: Optional[PascalCase] = None
    HzCalcMethod: Optional[HzCalcMethodEnum] = None
    TempCalcMethod: Optional[TempCalcMethodEnum] = None
    GpmFromHzMethod: Optional[GpmFromHzMethodEnum] = None
    ThermistorBeta: Optional[StrictInt] = None
    GallonsPerPulse: Optional[PositiveFloat] = None
    AsyncCaptureDeltaGpmX100: Optional[StrictInt] = None
    AsyncCaptureDeltaCelsiusX100: Optional[StrictInt] = None
    AsyncCaptureDeltaCtMicroAmps: Optional[PositiveInt] = None
    PicoBoardVariant: PicoBoardVariant
    MicropythonVersion: Optional[str] = None
    TypeName: Literal["pico.btu.meter.component.gt"] = "pico.btu.meter.component.gt"
    Version: Literal["001"] = "001"

    model_config = ConfigDict(use_enum_values=True)

    @model_validator(mode="after")
    def check_axiom_1(self) -> Self:
        """
        Axiom 1: ReadCtIffCtFields.
        ReadCt SHALL be true iff CtFundamentalChannelName, CtPlainChannelName,
        CtDeviceType, MainsHz, CtRatio, CtPrimaryTurns, CtBurdenOhms,
        CtGainX1000 and AsyncCaptureDeltaCtMicroAmps are all present; ReadCt
        SHALL be false iff all nine are absent.
        """
        present = [
            self.CtFundamentalChannelName is not None,
            self.CtPlainChannelName is not None,
            self.CtDeviceType is not None,
            self.MainsHz is not None,
            self.CtRatio is not None,
            self.CtPrimaryTurns is not None,
            self.CtBurdenOhms is not None,
            self.CtGainX1000 is not None,
            self.AsyncCaptureDeltaCtMicroAmps is not None,
        ]
        if (self.ReadCt and not all(present)) or (not self.ReadCt and any(present)):
            raise ValueError(
                f"Axiom 1 (ReadCtIffCtFields) failed: ReadCt {self.ReadCt} with "
                f"{sum(present)} of the nine CT fields present"
            )
        return self

    @model_validator(mode="after")
    def check_axiom_2(self) -> Self:
        """
        Axiom 2: MainsHzIsFiftyOrSixty.
        MainsHz, when present, SHALL be 50 or 60.
        """
        if self.MainsHz is not None and self.MainsHz not in (50, 60):
            raise ValueError(
                f"Axiom 2 (MainsHzIsFiftyOrSixty) failed: MainsHz {self.MainsHz}"
            )
        return self

    @model_validator(mode="after")
    def check_axiom_3(self) -> Self:
        """
        Axiom 3: ReadTempsIffTemperatureFields.
        ReadTemps SHALL be true iff HotChannelName, ColdChannelName,
        TempCalcMethod, ThermistorBeta and AsyncCaptureDeltaCelsiusX100 are
        all present; ReadTemps SHALL be false iff all five are absent.
        """
        present = [
            self.HotChannelName is not None,
            self.ColdChannelName is not None,
            self.TempCalcMethod is not None,
            self.ThermistorBeta is not None,
            self.AsyncCaptureDeltaCelsiusX100 is not None,
        ]
        if (self.ReadTemps and not all(present)) or (not self.ReadTemps and any(present)):
            raise ValueError(
                f"Axiom 3 (ReadTempsIffTemperatureFields) failed: ReadTemps "
                f"{self.ReadTemps} with {sum(present)} of the five temperature "
                "fields present"
            )
        return self

    @model_validator(mode="after")
    def check_axiom_4(self) -> Self:
        """
        Axiom 4: ReadFlowIffFlowFields.
        ReadFlow SHALL be true iff FlowChannelName, SendHz, FlowMeterType,
        HzCalcMethod, GpmFromHzMethod, GallonsPerPulse and
        AsyncCaptureDeltaGpmX100 are all present; ReadFlow SHALL be false iff
        all seven are absent.
        """
        present = [
            self.FlowChannelName is not None,
            self.SendHz is not None,
            self.FlowMeterType is not None,
            self.HzCalcMethod is not None,
            self.GpmFromHzMethod is not None,
            self.GallonsPerPulse is not None,
            self.AsyncCaptureDeltaGpmX100 is not None,
        ]
        if (self.ReadFlow and not all(present)) or (not self.ReadFlow and any(present)):
            raise ValueError(
                f"Axiom 4 (ReadFlowIffFlowFields) failed: ReadFlow {self.ReadFlow} "
                f"with {sum(present)} of the seven flow fields present"
            )
        return self

    @model_validator(mode="after")
    def check_axiom_5(self) -> Self:
        """
        Axiom 5: AtLeastOneSensorGroup.
        At least one of ReadFlow, ReadTemps and ReadCt SHALL be true.
        """
        if not (self.ReadFlow or self.ReadTemps or self.ReadCt):
            raise ValueError(
                "Axiom 5 (AtLeastOneSensorGroup) failed: ReadFlow, ReadTemps and "
                "ReadCt are all false"
            )
        return self
