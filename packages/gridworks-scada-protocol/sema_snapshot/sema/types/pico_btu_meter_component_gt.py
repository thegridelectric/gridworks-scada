from typing import Literal
from pydantic import StrictInt, model_validator
from sema_snapshot.sema.base import SemaType
from sema_snapshot.sema.enums import GpmFromHzMethod
from sema_snapshot.sema.enums import HzCalcMethod
from sema_snapshot.sema.enums import PicoBoardVariant
from sema_snapshot.sema.enums import TempCalcMethod
from sema_snapshot.sema.property_format import PascalCase
from sema_snapshot.sema.property_format import PositiveFloat
from sema_snapshot.sema.property_format import PositiveInt
from sema_snapshot.sema.property_format import SpaceheatName
from sema_snapshot.sema.property_format import UUID4Str


class PicoBtuMeterComponentGt(SemaType):
    """Sema: https://schemas.electricity.works/types/pico.btu.meter.component.gt/001"""

    component_id: UUID4Str
    device_type: PascalCase
    serial_number: str
    read_flow: bool
    read_temps: bool
    read_ct: bool
    flow_channel_name: SpaceheatName | None = None
    hot_channel_name: SpaceheatName | None = None
    cold_channel_name: SpaceheatName | None = None
    ct_fundamental_channel_name: SpaceheatName | None = None
    ct_plain_channel_name: SpaceheatName | None = None
    ct_device_type: PascalCase | None = None
    mains_hz: PositiveInt | None = None
    ct_ratio: PositiveInt | None = None
    ct_primary_turns: PositiveInt | None = None
    ct_burden_ohms: PositiveInt | None = None
    ct_gain_x1000: PositiveInt | None = None
    send_hz: bool | None = None
    flow_meter_type: PascalCase | None = None
    hz_calc_method: HzCalcMethod | None = None
    temp_calc_method: TempCalcMethod | None = None
    gpm_from_hz_method: GpmFromHzMethod | None = None
    thermistor_beta: StrictInt | None = None
    gallons_per_pulse: PositiveFloat | None = None
    async_capture_delta_gpm_x100: StrictInt | None = None
    async_capture_delta_celsius_x100: StrictInt | None = None
    async_capture_delta_ct_micro_amps: PositiveInt | None = None
    display_name: str | None = None
    hw_uid: str | None = None
    pico_board_variant: PicoBoardVariant
    micropython_version: str | None = None
    type_name: Literal["pico.btu.meter.component.gt"] = "pico.btu.meter.component.gt"
    version: Literal["001"] = "001"

    @model_validator(mode="after")
    def check_axiom_1(self) -> "PicoBtuMeterComponentGt":
        """
        Axiom 1: ReadCtIffCtFields
        ReadCt SHALL be true iff CtFundamentalChannelName, CtPlainChannelName, CtDeviceType,
        MainsHz, CtRatio, CtPrimaryTurns, CtBurdenOhms, CtGainX1000 and
        AsyncCaptureDeltaCtMicroAmps are all present; ReadCt SHALL be false iff all nine
        are absent.
        """
        present = [
            self.ct_fundamental_channel_name is not None,
            self.ct_plain_channel_name is not None,
            self.ct_device_type is not None,
            self.mains_hz is not None,
            self.ct_ratio is not None,
            self.ct_primary_turns is not None,
            self.ct_burden_ohms is not None,
            self.ct_gain_x1000 is not None,
            self.async_capture_delta_ct_micro_amps is not None,
        ]
        if self.read_ct and not all(present):
            raise ValueError(
                "Axiom 1: ReadCt is true, so CtFundamentalChannelName, CtPlainChannelName, "
                "CtDeviceType, MainsHz, CtRatio, CtPrimaryTurns, CtBurdenOhms, CtGainX1000 and "
                "AsyncCaptureDeltaCtMicroAmps must all be present."
            )
        if not self.read_ct and any(present):
            raise ValueError(
                "Axiom 1: ReadCt is false, so CtFundamentalChannelName, CtPlainChannelName, "
                "CtDeviceType, MainsHz, CtRatio, CtPrimaryTurns, CtBurdenOhms, CtGainX1000 and "
                "AsyncCaptureDeltaCtMicroAmps must all be absent."
            )
        return self

    @model_validator(mode="after")
    def check_axiom_2(self) -> "PicoBtuMeterComponentGt":
        """
        Axiom 2: MainsHzIsFiftyOrSixty
        MainsHz, when present, SHALL be 50 or 60.
        """
        if self.mains_hz is not None and self.mains_hz not in (50, 60):
            raise ValueError(f"Axiom 2: MainsHz must be 50 or 60, got {self.mains_hz}.")
        return self

    @model_validator(mode="after")
    def check_axiom_3(self) -> "PicoBtuMeterComponentGt":
        """
        Axiom 3: ReadTempsIffTemperatureFields
        ReadTemps SHALL be true iff HotChannelName, ColdChannelName, TempCalcMethod,
        ThermistorBeta and AsyncCaptureDeltaCelsiusX100 are all present; ReadTemps SHALL
        be false iff all five are absent.
        """
        present = [
            self.hot_channel_name is not None,
            self.cold_channel_name is not None,
            self.temp_calc_method is not None,
            self.thermistor_beta is not None,
            self.async_capture_delta_celsius_x100 is not None,
        ]
        if self.read_temps and not all(present):
            raise ValueError(
                "Axiom 3: ReadTemps is true, so HotChannelName, ColdChannelName, "
                "TempCalcMethod, ThermistorBeta and AsyncCaptureDeltaCelsiusX100 must all "
                "be present."
            )
        if not self.read_temps and any(present):
            raise ValueError(
                "Axiom 3: ReadTemps is false, so HotChannelName, ColdChannelName, "
                "TempCalcMethod, ThermistorBeta and AsyncCaptureDeltaCelsiusX100 must all "
                "be absent."
            )
        return self

    @model_validator(mode="after")
    def check_axiom_4(self) -> "PicoBtuMeterComponentGt":
        """
        Axiom 4: ReadFlowIffFlowFields
        ReadFlow SHALL be true iff FlowChannelName, SendHz, FlowMeterType, HzCalcMethod,
        GpmFromHzMethod, GallonsPerPulse and AsyncCaptureDeltaGpmX100 are all present;
        ReadFlow SHALL be false iff all seven are absent.
        """
        present = [
            self.flow_channel_name is not None,
            self.send_hz is not None,
            self.flow_meter_type is not None,
            self.hz_calc_method is not None,
            self.gpm_from_hz_method is not None,
            self.gallons_per_pulse is not None,
            self.async_capture_delta_gpm_x100 is not None,
        ]
        if self.read_flow and not all(present):
            raise ValueError(
                "Axiom 4: ReadFlow is true, so FlowChannelName, SendHz, FlowMeterType, "
                "HzCalcMethod, GpmFromHzMethod, GallonsPerPulse and AsyncCaptureDeltaGpmX100 "
                "must all be present."
            )
        if not self.read_flow and any(present):
            raise ValueError(
                "Axiom 4: ReadFlow is false, so FlowChannelName, SendHz, FlowMeterType, "
                "HzCalcMethod, GpmFromHzMethod, GallonsPerPulse and AsyncCaptureDeltaGpmX100 "
                "must all be absent."
            )
        return self

    @model_validator(mode="after")
    def check_axiom_5(self) -> "PicoBtuMeterComponentGt":
        """
        Axiom 5: AtLeastOneSensorGroup
        At least one of ReadFlow, ReadTemps and ReadCt SHALL be true.
        """
        if not (self.read_flow or self.read_temps or self.read_ct):
            raise ValueError(
                "Axiom 5: at least one of ReadFlow, ReadTemps and ReadCt must be true."
            )
        return self
