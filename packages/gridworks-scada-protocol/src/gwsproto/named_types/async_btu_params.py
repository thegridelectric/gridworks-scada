from typing import Literal, Optional
from typing_extensions import Self

from pydantic import PositiveFloat, PositiveInt, StrictFloat, StrictInt, model_validator
from gwsproto.enums import PicoBoardVariant
from gwsproto.property_format import FirmwareCommit, MacAddress, PascalCase, SpaceheatName
from gwsproto.type_helpers.gwsproto_sema_type import GwsprotoSemaType


class AsyncBtuParams(GwsprotoSemaType):
    """Sema: https://schemas.electricity.works/types/async.btu.params/120"""

    HwUid: str
    ActorNodeName: SpaceheatName
    ReadFlow: bool
    FlowChannelName: Optional[SpaceheatName] = None
    SendHz: Optional[bool] = None
    ReadCt: bool
    ReadTemps: bool
    HotChannelName: Optional[SpaceheatName] = None
    ColdChannelName: Optional[SpaceheatName] = None
    CtFundamentalChannelName: Optional[SpaceheatName] = None
    CtDeviceType: Optional[PascalCase] = None
    CtPlainChannelName: Optional[SpaceheatName] = None
    MainsHz: Optional[PositiveInt] = None
    CtRatio: Optional[PositiveInt] = None
    CtPrimaryTurns: Optional[PositiveInt] = None
    CtBurdenOhms: Optional[PositiveInt] = None
    CtGainX1000: Optional[PositiveInt] = None
    ThermistorBeta: Optional[StrictInt] = None
    CapturePeriodS: PositiveInt
    GallonsPerPulse: Optional[PositiveFloat] = None
    AsyncCaptureDeltaGpmX100: Optional[PositiveInt] = None
    AsyncCaptureDeltaCelsiusX100: Optional[PositiveInt] = None
    AsyncCaptureDeltaCtMicroAmps: Optional[PositiveInt] = None
    CaptureOffsetS: Optional[StrictFloat] = None
    PicoBoardVariant: PicoBoardVariant
    MicropythonVersion: str
    FirmwareCommit: FirmwareCommit
    MacAddress: MacAddress
    TypeName: Literal["async.btu.params"] = "async.btu.params"
    Version: Literal["120"] = "120"

    @model_validator(mode="after")
    def check_axiom_1(self) -> Self:
        """
        Axiom 1: ReadCtIffCtFields.
        ReadCt is true iff CtFundamentalChannelName, CtPlainChannelName,
        CtDeviceType, MainsHz, CtRatio, CtPrimaryTurns, CtBurdenOhms,
        CtGainX1000 and AsyncCaptureDeltaCtMicroAmps are all present; ReadCt
        is false iff all nine are absent.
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
        ReadTemps is true iff HotChannelName, ColdChannelName, ThermistorBeta
        and AsyncCaptureDeltaCelsiusX100 are all present; ReadTemps is false
        iff all four are absent.
        """
        present = [
            self.HotChannelName is not None,
            self.ColdChannelName is not None,
            self.ThermistorBeta is not None,
            self.AsyncCaptureDeltaCelsiusX100 is not None,
        ]
        if (self.ReadTemps and not all(present)) or (not self.ReadTemps and any(present)):
            raise ValueError(
                f"Axiom 3 (ReadTempsIffTemperatureFields) failed: ReadTemps "
                f"{self.ReadTemps} with {sum(present)} of the four temperature "
                "fields present"
            )
        return self

    @model_validator(mode="after")
    def check_axiom_4(self) -> Self:
        """
        Axiom 4: ReadFlowIffFlowFields.
        ReadFlow is true iff FlowChannelName, SendHz, GallonsPerPulse and
        AsyncCaptureDeltaGpmX100 are all present; ReadFlow is false iff all
        four are absent.
        """
        present = [
            self.FlowChannelName is not None,
            self.SendHz is not None,
            self.GallonsPerPulse is not None,
            self.AsyncCaptureDeltaGpmX100 is not None,
        ]
        if (self.ReadFlow and not all(present)) or (not self.ReadFlow and any(present)):
            raise ValueError(
                f"Axiom 4 (ReadFlowIffFlowFields) failed: ReadFlow {self.ReadFlow} "
                f"with {sum(present)} of the four flow fields present"
            )
        return self
