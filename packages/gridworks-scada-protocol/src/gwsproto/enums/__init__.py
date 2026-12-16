"""
GridWorks Enums used in scada, the Application Shared Language (ASL) used by SCADA
devices and AtomicTNodes to communicate with each other. These enums play a specific structural
role as semantic "glue" within ASLs.

Application Shared Languages are an evolution of the concept of Application Programming Interfaces.
In a nutshell, an API can be viewed as a rather restricted version of an SAL, where only one application
has anything complex/interesting to say and, in general, the developers/owners of that application
have sole responsibility for managing the versioning and changing of that API. Note also that SALs
do not make any a priori assumption about the relationship (i.e. the default client/server for an API)
or the message delivery mechanism (i.e. via default GET/POST to RESTful URLs). For more information
on these ideas:
  - [GridWorks Enums](https://gridwork-type-registry.readthedocs.io/en/latest/types.html)
  - [GridWorks Types](https://gridwork-type-registry.readthedocs.io/en/latest/types.html)
  - [ASLs](https://gridwork-type-registry.readthedocs.io/en/latest/asls.html)
 """

from typing import Annotated

from pydantic import BeforeValidator

from gwsproto.enums.actor_class import ActorClass
from gwsproto.enums.aquastat_control import AquastatControl
from gwsproto.enums.base_g_node_class import BaseGNodeClass
from gwsproto.enums.g_node_class import GNodeClass
from gwsproto.enums.change_aquastat_control import ChangeAquastatControl
from gwsproto.enums.change_heat_pump_control import ChangeHeatPumpControl
from gwsproto.enums.change_keep_send import ChangeKeepSend
from gwsproto.enums.change_primary_pump_control import ChangePrimaryPumpControl
from gwsproto.enums.change_relay_pin import ChangeRelayPin
from gwsproto.enums.change_relay_state import ChangeRelayState
from gwsproto.enums.change_store_flow_relay import ChangeStoreFlowRelay
from gwsproto.enums.change_valve_state import ChangeValveState
from gwsproto.enums.change_zone_call_source import ChangeZoneCallSource
from gwsproto.enums.day_of_week import DayOfWeek
from gwsproto.enums.electric_utility import ElectricUtility
from gwsproto.enums.holiday_observance import HolidayObservance
from gwsproto.enums.tou_period import TouPeriod
from gwsproto.enums.device_type import DeviceType
from gwsproto.enums.dispatch_refusal_reason import DispatchRefusalReason
from gwsproto.enums.flo_refusal_reason import FloRefusalReason
from gwsproto.enums.move_sieg_valve import MoveSiegValve
from gwsproto.enums.nolan_lc_buffer_only_state import NolanLcBufferOnlyState
from gwsproto.enums.sieg_loop_strategy import SiegLoopStrategy
from gwsproto.enums.sieg_valve_state import SiegValveState
from gwsproto.enums.sim_device_type import SimDeviceType
from gwsproto.enums.emission_method import EmissionMethod
from gwsproto.enums.fsm_report_type import FsmReportType
from gwsproto.enums.g_node_status import GNodeStatus
from gwsproto.enums.gpio_sense_mode import GpioSenseMode
from gwsproto.enums.gpm_from_hz_method import GpmFromHzMethod
from gwsproto.enums.scada_cmd_refusal_reason import ScadaCmdRefusalReason
from gwsproto.enums.standby_posture import StandbyPosture
from gwsproto.enums.ta_validation_state import TaValidationState
from gwsproto.enums.gw_str_enum import GwStrEnum, SemaEnum
from gwsproto.enums.gw_zone_emitter_type import GwZoneEmitterType
from gwsproto.enums.heat_call_interpretation import HeatCallInterpretation
from gwsproto.enums.heat_pump_control import HeatPumpControl
from gwsproto.enums.five_v_boss_state import FiveVBossState
from gwsproto.enums.hp_boss_state import HpBossState
from gwsproto.enums.hp_loop_keep_send import HpLoopKeepSend
from gwsproto.enums.hz_calc_method import HzCalcMethod
from gwsproto.enums.i2c_adc_channel import I2cAdcChannel
from gwsproto.enums.i2c_adc_type import I2cAdcType
from gwsproto.enums.i2c_dac_channel import I2cDacChannel
from gwsproto.enums.i2c_dac_type import I2cDacType
from gwsproto.enums.i2c_expander_type import I2cExpanderType
from gwsproto.enums.i2c_mux_type import I2cMuxType
from gwsproto.enums.i2c_operation import I2cOperation
from gwsproto.enums.leaf_ally_all_tanks_event import LeafAllyAllTanksEvent
from gwsproto.enums.leaf_ally_all_tanks_state import LeafAllyAllTanksState
from gwsproto.enums.leaf_ally_buffer_only_event import LeafAllyBufferOnlyEvent
from gwsproto.enums.leaf_ally_buffer_only_state import LeafAllyBufferOnlyState
from gwsproto.enums.local_control_all_tanks_event import LocalControlAllTanksEvent
from gwsproto.enums.local_control_all_tanks_state import LocalControlAllTanksState
from gwsproto.enums.local_control_buffer_only_event import LocalControlBufferOnlyEvent
from gwsproto.enums.local_control_buffer_only_state import LocalControlBufferOnlyState
from gwsproto.enums.local_control_top_event import LocalControlTopEvent
from gwsproto.enums.local_control_top_state import LocalControlTopState
from gwsproto.enums.log_level import LogLevel
from gwsproto.enums.main_auto_event import MainAutoEvent
from gwsproto.enums.main_auto_state import MainAutoState
from gwsproto.enums.market_price_unit import MarketPriceUnit
from gwsproto.enums.market_quantity_unit import MarketQuantityUnit
from gwsproto.enums.market_product_name import MarketProductName
from gwsproto.enums.price_component_name import PriceComponentName
from gwsproto.enums.pico_board_variant import PicoBoardVariant
from gwsproto.enums.pico_reset_cause import PicoResetCause
from gwsproto.enums.primary_flow_source import PrimaryFlowSource
from gwsproto.enums.circulator_role import CirculatorRole
from gwsproto.enums.primary_pump_owner import PrimaryPumpOwner
from gwsproto.enums.refrigerant_cycle import RefrigerantCycle
from gwsproto.enums.pico_cycler_event import PicoCyclerEvent
from gwsproto.enums.pico_cycler_state import PicoCyclerState
from gwsproto.enums.reboot_picos import RebootPicos
from gwsproto.enums.primary_pump_control import PrimaryPumpControl
from gwsproto.enums.quantity import Quantity
from gwsproto.enums.relay_closed_or_open import RelayClosedOrOpen
from gwsproto.enums.relay_energization_state import RelayEnergizationState
from gwsproto.enums.relay_pin_state import RelayPinState
from gwsproto.enums.relay_wiring_config import RelayWiringConfig
from gwsproto.enums.seasonal_storage_mode import SeasonalStorageMode
from gwsproto.enums.service_mode import ServiceMode
from gwsproto.enums.setpoint_phase import SetpointPhase
from gwsproto.enums.single_pico_state import SinglePicoState
from gwsproto.enums.slow_dispatch_contract_status import SlowDispatchContractStatus
from gwsproto.enums.spaceheat_unit import SpaceheatUnit
from gwsproto.enums.spruce_hack_hp_state import SpruceHackHpState
from gwsproto.enums.store_flow_relay import StoreFlowRelay
from gwsproto.enums.telemetry_name import TelemetryName
from gwsproto.enums.temp_calc_method import TempCalcMethod
from gwsproto.enums.thermistor_data_method import ThermistorDataMethod
from gwsproto.enums.thermostat_kind import ThermostatKind
from gwsproto.enums.top_event import TopEvent
from gwsproto.enums.top_state import TopState
from gwsproto.enums.turn_5v_on_off import Turn5VOnOff
from gwsproto.enums.turn_hp_on_off import TurnHpOnOff
from gwsproto.enums.unit import Unit
from gwsproto.enums.weather_forecast_fidelity import WeatherForecastFidelity
from gwsproto.enums.valve_open_or_closed import ValveOpenOrClosed
from gwsproto.enums.zone_call_circuit_event import ZoneCallCircuitEvent
from gwsproto.enums.zone_call_circuit_state import ZoneCallCircuitState
from gwsproto.enums.zone_call_source import ZoneCallSource
from gwsproto.enums.zone_circuit_governance_event import ZoneCircuitGovernanceEvent
from gwsproto.enums.zone_circuit_governance_state import ZoneCircuitGovernanceState
from gwsproto.enums.zone_setpoint_source import ZoneSetpointSource



def device_type_by_membership(value: object) -> DeviceType | SimDeviceType:
    """Resolve a device category by exact membership in one of the two
    vocabularies. Each enum decodes an unknown name to its default, so
    constructing either enum directly cannot tell a stale name from a name
    in the other vocabulary; the membership test refuses a name outside
    both at the field."""
    if isinstance(value, (DeviceType, SimDeviceType)):
        return value
    if value in DeviceType.values():
        return DeviceType(value)
    if value in SimDeviceType.values():
        return SimDeviceType(value)
    raise ValueError(f"'{value}' is not a gw1.device.type or gw1.sim.device.type value")


AnyDeviceType = Annotated[
    DeviceType | SimDeviceType, BeforeValidator(device_type_by_membership)
]
"""The device category a component is built on: a real device (gw1.device.type)
or a simulated one (gw1.sim.device.type). The two vocabularies are disjoint, so
the value's membership says which it is."""

__all__ = [
    "ActorClass",
    "AnyDeviceType",
    "AquastatControl",
    "BaseGNodeClass",
    "GNodeClass",
    "ChangeAquastatControl",
    "ChangeHeatPumpControl",
    "ChangeKeepSend",
    "ChangePrimaryPumpControl",
    "ChangeRelayPin",
    "ChangeRelayState",
    "ChangeStoreFlowRelay",
    "ChangeValveState",
    "ChangeZoneCallSource",
    "DayOfWeek",
    "ElectricUtility",
    "HolidayObservance",
    "TouPeriod",
    "DeviceType",
    "DispatchRefusalReason",
    "FloRefusalReason",
    "MoveSiegValve",
    "NolanLcBufferOnlyState",
    "SiegLoopStrategy",
    "SiegValveState",
    "SimDeviceType",
    "EmissionMethod",
    "FsmReportType",
    "GNodeStatus",
    "GpioSenseMode",
    "GpmFromHzMethod",
    "ScadaCmdRefusalReason",
    "StandbyPosture",
    "TaValidationState",
    "GwStrEnum",
    "GwZoneEmitterType",
    "HeatCallInterpretation",
    "HeatPumpControl",
    "FiveVBossState",
    "HpBossState",
    "HpLoopKeepSend",
    "HzCalcMethod",
    "I2cAdcChannel",
    "I2cAdcType",
    "I2cDacChannel",
    "I2cDacType",
    "I2cExpanderType",
    "I2cMuxType",
    "I2cOperation",
    "LeafAllyAllTanksEvent",
    "LeafAllyAllTanksState",
    "LeafAllyBufferOnlyEvent",
    "LeafAllyBufferOnlyState",
    "LocalControlAllTanksEvent",
    "LocalControlAllTanksState",
    "LocalControlBufferOnlyEvent",
    "LocalControlBufferOnlyState",
    "LocalControlTopEvent",
    "LocalControlTopState",
    "LogLevel",
    "MainAutoEvent",
    "MainAutoState",
    "MarketPriceUnit",
    "MarketQuantityUnit",
    "MarketProductName",
    "PriceComponentName",
    "PicoBoardVariant",
    "PicoResetCause",
    "PrimaryFlowSource",
    "CirculatorRole",
    "PrimaryPumpOwner",
    "RefrigerantCycle",
    "PicoCyclerEvent",
    "PicoCyclerState",
    "RebootPicos",
    "PrimaryPumpControl",
    "Quantity",
    "RelayClosedOrOpen",
    "RelayEnergizationState",
    "RelayPinState",
    "RelayWiringConfig",
    "SeasonalStorageMode",
    "SemaEnum",
    "ServiceMode",
    "SetpointPhase",
    "SinglePicoState",
    "SlowDispatchContractStatus",
    "SpaceheatUnit",
    "SpruceHackHpState",
    "StoreFlowRelay",
    "TelemetryName",
    "TempCalcMethod",
    "ThermistorDataMethod",
    "ThermostatKind",
    "TopEvent",
    "TopState",
    "Turn5VOnOff",
    "TurnHpOnOff",
    "Unit",
    "WeatherForecastFidelity",
    "ValveOpenOrClosed",
    "ZoneCallCircuitEvent",
    "ZoneCallCircuitState",
    "ZoneCallSource",
    "ZoneCircuitGovernanceEvent",
    "ZoneCircuitGovernanceState",
    "ZoneSetpointSource",
]
