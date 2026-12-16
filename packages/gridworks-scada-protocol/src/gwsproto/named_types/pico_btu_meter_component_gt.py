from typing import Literal, Optional

from pydantic import ConfigDict, PositiveInt, StrictInt, model_validator
from typing_extensions import Self

from gwsproto.enums import (
    GpmFromHzMethod,
    HzCalcMethod,
    PicoBoardVariant,
)
# Aliased: the optional field of the same name would shadow it.
from gwsproto.enums import TempCalcMethod as TempCalcMethodEnum
from gwsproto.type_helpers.component_base import DeviceComponentBase
from gwsproto.property_format import (
    SpaceheatName,
)


class PicoBtuMeterComponentGt(DeviceComponentBase):
    """
    Sema: https://schemas.electricity.works/types/pico.btu.meter.component.gt/000
    """

    SerialNumber: str
    FlowChannelName: SpaceheatName
    HotChannelName: Optional[SpaceheatName] = None
    ColdChannelName: Optional[SpaceheatName] = None
    CtFundamentalChannelName: Optional[SpaceheatName] = None
    CtPlainChannelName: Optional[SpaceheatName] = None
    ReadTemps: bool
    ReadCt: bool
    MainsHz: Optional[PositiveInt] = None
    CtRatio: Optional[PositiveInt] = None
    CtPrimaryTurns: Optional[PositiveInt] = None
    CtBurdenOhms: Optional[PositiveInt] = None
    CtGainX1000: Optional[PositiveInt] = None
    SendHz: bool
    FlowMeterType: str
    HzCalcMethod: HzCalcMethod
    TempCalcMethod: Optional[TempCalcMethodEnum] = None
    GpmFromHzMethod: GpmFromHzMethod
    ThermistorBeta: Optional[StrictInt] = None
    GallonsPerPulse: float
    AsyncCaptureDeltaGpmX100: StrictInt
    AsyncCaptureDeltaCelsiusX100: Optional[StrictInt] = None
    AsyncCaptureDeltaCtMicroAmps: Optional[PositiveInt] = None
    PicoBoardVariant: PicoBoardVariant
    MicropythonVersion: Optional[str] = None
    TypeName: Literal["pico.btu.meter.component.gt"] = "pico.btu.meter.component.gt"
    Version: Literal["000"] = "000"

    model_config = ConfigDict(use_enum_values=True)

    @model_validator(mode="after")
    def check_axiom_1(self) -> Self:
        """
        Axiom 1: ReadCtIffCtFields.
        ReadCt SHALL be true iff CtFundamentalChannelName, CtPlainChannelName,
        MainsHz, CtRatio, CtPrimaryTurns, CtBurdenOhms, CtGainX1000 and
        AsyncCaptureDeltaCtMicroAmps are all present; ReadCt SHALL be false iff
        all eight are absent.
        """
        present = [
            self.CtFundamentalChannelName is not None,
            self.CtPlainChannelName is not None,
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
                f"{sum(present)} of the eight CT fields present"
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
