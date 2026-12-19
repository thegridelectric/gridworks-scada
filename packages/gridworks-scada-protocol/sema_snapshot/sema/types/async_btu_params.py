from typing import Literal
from pydantic import StrictFloat, StrictInt, model_validator
from sema_snapshot.sema.base import SemaType
from sema_snapshot.sema.enums import PicoBoardVariant
from sema_snapshot.sema.property_format import FirmwareCommit
from sema_snapshot.sema.property_format import MacAddress
from sema_snapshot.sema.property_format import PascalCase
from sema_snapshot.sema.property_format import PositiveFloat
from sema_snapshot.sema.property_format import PositiveInt
from sema_snapshot.sema.property_format import SpaceheatName


class AsyncBtuParams(SemaType):
    """Sema: https://schemas.electricity.works/types/async.btu.params/120"""

    hw_uid: str
    actor_node_name: SpaceheatName
    read_flow: bool
    flow_channel_name: SpaceheatName | None = None
    send_hz: bool | None = None
    read_ct: bool
    read_temps: bool
    hot_channel_name: SpaceheatName | None = None
    cold_channel_name: SpaceheatName | None = None
    ct_fundamental_channel_name: SpaceheatName | None = None
    ct_device_type: PascalCase | None = None
    ct_plain_channel_name: SpaceheatName | None = None
    mains_hz: PositiveInt | None = None
    ct_ratio: PositiveInt | None = None
    ct_primary_turns: PositiveInt | None = None
    ct_burden_ohms: PositiveInt | None = None
    ct_gain_x1000: PositiveInt | None = None
    thermistor_beta: StrictInt | None = None
    capture_period_s: PositiveInt
    gallons_per_pulse: PositiveFloat | None = None
    async_capture_delta_gpm_x100: PositiveInt | None = None
    async_capture_delta_celsius_x100: PositiveInt | None = None
    async_capture_delta_ct_micro_amps: PositiveInt | None = None
    capture_offset_s: StrictFloat | None = None
    pico_board_variant: PicoBoardVariant
    micropython_version: str
    firmware_commit: FirmwareCommit
    mac_address: MacAddress
    type_name: Literal["async.btu.params"] = "async.btu.params"
    version: Literal["120"] = "120"

    @model_validator(mode="after")
    def check_axiom_1(self) -> "AsyncBtuParams":
        """
        Axiom 1: ReadCtIffCtFields
        ReadCt is true iff CtFundamentalChannelName, CtPlainChannelName, CtDeviceType,
        MainsHz, CtRatio, CtPrimaryTurns, CtBurdenOhms, CtGainX1000 and
        AsyncCaptureDeltaCtMicroAmps are all present; ReadCt is false iff all nine are
        absent.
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
    def check_axiom_2(self) -> "AsyncBtuParams":
        """
        Axiom 2: MainsHzIsFiftyOrSixty
        MainsHz, when present, SHALL be 50 or 60.
        """
        if self.mains_hz is not None and self.mains_hz not in (50, 60):
            raise ValueError(f"Axiom 2: MainsHz must be 50 or 60, got {self.mains_hz}.")
        return self

    @model_validator(mode="after")
    def check_axiom_3(self) -> "AsyncBtuParams":
        """
        Axiom 3: ReadTempsIffTemperatureFields
        ReadTemps is true iff HotChannelName, ColdChannelName, ThermistorBeta and
        AsyncCaptureDeltaCelsiusX100 are all present; ReadTemps is false iff all four are
        absent.
        """
        present = [
            self.hot_channel_name is not None,
            self.cold_channel_name is not None,
            self.thermistor_beta is not None,
            self.async_capture_delta_celsius_x100 is not None,
        ]
        if self.read_temps and not all(present):
            raise ValueError(
                "Axiom 3: ReadTemps is true, so HotChannelName, ColdChannelName, "
                "ThermistorBeta and AsyncCaptureDeltaCelsiusX100 must all be present."
            )
        if not self.read_temps and any(present):
            raise ValueError(
                "Axiom 3: ReadTemps is false, so HotChannelName, ColdChannelName, "
                "ThermistorBeta and AsyncCaptureDeltaCelsiusX100 must all be absent."
            )
        return self

    @model_validator(mode="after")
    def check_axiom_4(self) -> "AsyncBtuParams":
        """
        Axiom 4: ReadFlowIffFlowFields
        ReadFlow is true iff FlowChannelName, SendHz, GallonsPerPulse and
        AsyncCaptureDeltaGpmX100 are all present; ReadFlow is false iff all four are absent.
        """
        present = [
            self.flow_channel_name is not None,
            self.send_hz is not None,
            self.gallons_per_pulse is not None,
            self.async_capture_delta_gpm_x100 is not None,
        ]
        if self.read_flow and not all(present):
            raise ValueError(
                "Axiom 4: ReadFlow is true, so FlowChannelName, SendHz, GallonsPerPulse and "
                "AsyncCaptureDeltaGpmX100 must all be present."
            )
        if not self.read_flow and any(present):
            raise ValueError(
                "Axiom 4: ReadFlow is false, so FlowChannelName, SendHz, GallonsPerPulse and "
                "AsyncCaptureDeltaGpmX100 must all be absent."
            )
        return self
