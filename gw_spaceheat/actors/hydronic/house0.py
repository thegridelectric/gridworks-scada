"""House0 hydronic knowledge: actuation choreography (HP, store valve,
pumps, aquastat, sieg, tstat common, 0-10V defaults) and plant judgment
(buffer/storage state, defrost). Inherited ONLY by House0 control impls.
Moved verbatim from sh_node_actor.py (partition spoke); upgrades land
separately."""

import time
import uuid
from typing import Optional
from pydantic import ValidationError
from gwsproto.data_classes.sh_node import ShNode
from gwsproto.enums import (
    ActorClass,
    ChangeAquastatControl,
    ChangeHeatPumpControl,
    ChangeKeepSend,
    ChangePrimaryPumpControl,
    ChangeRelayState,
    ChangeStoreFlowRelay,
    StoreFlowRelay,
)
from gwsproto.named_types import AnalogDispatch, FsmEvent, SingleMachineState
from gwsproto.names.house0.node_names import House0NodeNames
from gwsproto.names.hydronic_spaceheat.node_names import (
    HydronicSpaceheatNodeNames as HSNN,
)
from gwsproto.names.hydronic_spaceheat.channel_names import HydronicSpaceheatChannelNames as HCN
from actors.hp_boss.sensing import DEFROST_SIGNATURES
from actors.hydronic.cold import ColdJudgmentNode
from actors.hydronic.shared import buffer_fresh, near_term_rswt_f
from sema_to_dc import zero_ten_power_on_volts_times_ten


class House0Hydronic(ColdJudgmentNode):
    """The House0 plant surface."""

    # With KeepBufferEmpty, how far over the near-term RSWT the top of the
    # buffer is charged. Together with the charge starting under the RSWT, this
    # is the band that keeps the store pump and valve from switching too often.
    LOW_BUFFER_MARGIN_F = 5
    # With KeepBufferEmpty, a buffer layer this close under the top of the store,
    # or warmer, has all the heat the store can give it.
    LOW_BUFFER_STORE_MARGIN_F = 3

    def close_tstat_common_relay(self, from_node: Optional[ShNode] = None) -> None:
        """
        Close tstat common relay (de-energizing relay 2).
        Will log an error and do nothing if not the boss of this relay
        """
        if from_node is None:
            from_node = self.node
        try:
            event = FsmEvent(
                FromHandle=from_node.handle,
                ToHandle=self.layout.tstat_common_relay.handle,
                EventType=ChangeRelayState.enum_name(),
                EventName=ChangeRelayState.CloseRelay,
                SendTimeUnixMs=int(time.time() * 1000),
                TriggerId=str(uuid.uuid4()),
            )
            self._send_to(self.layout.tstat_common_relay, event, from_node)
            self.log(f"{from_node.handle} sending CloseRelay to {self.layout.tstat_common_relay.handle}")
        except ValidationError as e:
            self.log(f"Tried to change a relay but didn't have the rights: {e}")

    def open_tstat_common_relay(self, from_node: Optional[ShNode] = None) -> None:
        """
        Open tstat common relay (energizing relay 2).
        Will log an error and do nothing if not the boss of this relay
        """
        if from_node is None:
            from_node = self.node
        try:
            event = FsmEvent(
                FromHandle=from_node.handle,
                ToHandle=self.layout.tstat_common_relay.handle,
                EventType=ChangeRelayState.enum_name(),
                EventName=ChangeRelayState.OpenRelay,
                SendTimeUnixMs=int(time.time() * 1000),
                TriggerId=str(uuid.uuid4()),
            )
            self._send_to(self.layout.tstat_common_relay, event, from_node)
            self.log(f"{from_node.handle} sending OpenRelay to {self.layout.tstat_common_relay.handle}")
        except ValidationError as e:
            self.log(f"Tried to change a relay but didn't have the rights: {e}")

    def valved_to_discharge_store(self, from_node: Optional[ShNode] = None) -> None:
        """
        Set valves to discharge store (de-energizing) store_charge_discharge_relay (3).
        Will log an error and do nothing if not the boss of this relay
        """
        if from_node is None:
            from_node = self.node
        try:
            event = FsmEvent(
                FromHandle=from_node.handle,
                ToHandle=self.layout.store_charge_discharge_relay.handle,
                EventType=ChangeStoreFlowRelay.enum_name(),
                EventName=ChangeStoreFlowRelay.DischargeStore,
                SendTimeUnixMs=int(time.time() * 1000),
                TriggerId=str(uuid.uuid4()),
            )
            self._send_to(self.layout.store_charge_discharge_relay, event, from_node)
            self.log(
                f"{from_node.handle} sending DischargeStore to Store ChargeDischarge {self.layout.store_charge_discharge_relay.handle}"
            )
        except ValidationError as e:
            self.log(f"Tried to change the charge/discharge store relay but didn't have the rights: {e}")

    def valved_to_charge_store(self, from_node: Optional[ShNode] = None) -> None:
        """
        Set valves to charge store (energizing) store_charge_discharge_relay (3).
        Will log an error and do nothing if not the boss of this relay
        """
        if from_node is None:
            from_node = self.node
        try:
            event = FsmEvent(
                FromHandle=from_node.handle,
                ToHandle=self.layout.store_charge_discharge_relay.handle,
                EventType=ChangeStoreFlowRelay.enum_name(),
                EventName=ChangeStoreFlowRelay.ChargeStore,
                SendTimeUnixMs=int(time.time() * 1000),
                TriggerId=str(uuid.uuid4()),
            )
            self._send_to(self.layout.store_charge_discharge_relay, event, from_node)
            self.log(
                f"{from_node.handle} sending ChargeStore to Store ChargeDischarge {self.layout.store_charge_discharge_relay.handle}"
            )
        except ValidationError as e:
            self.log(f"Tried to change a relay but didn't have the rights: {e}")

    def hp_failsafe_switch_to_aquastat(self, from_node: Optional[ShNode] = None) -> None:
        """
        Set the hp control to Aquastat by de-energizing hp_failsafe_relay (5)
        Will log an error and do nothing if not the boss of this relay
        """
        if from_node is None:
            from_node = self.node
        try:
            event = FsmEvent(
                FromHandle=from_node.handle,
                ToHandle=self.layout.hp_failsafe_relay.handle,
                EventType=ChangeHeatPumpControl.enum_name(),
                EventName=ChangeHeatPumpControl.SwitchToTankAquastat,
                SendTimeUnixMs=int(time.time() * 1000),
                TriggerId=str(uuid.uuid4()),
            )
            self._send_to(self.layout.hp_failsafe_relay, event, from_node)
            self.log(
                f"{from_node.handle} sending SwitchToTankAquastat to Hp Failsafe {self.layout.hp_failsafe_relay.handle}"
            )
        except ValidationError as e:
            self.log(f"Tried to change a relay but didn't have the rights: {e}")

    def hp_failsafe_switch_to_scada(self, from_node: Optional[ShNode] = None) -> None:
        """
        Set the hp control to Scada by energizing hp_failsafe_relay (5)
        Will log an error and do nothing if not the boss of this relay
        """
        if from_node is None:
            from_node = self.node
        try:
            event = FsmEvent(
                FromHandle=from_node.handle,
                ToHandle=self.layout.hp_failsafe_relay.handle,
                EventType=ChangeHeatPumpControl.enum_name(),
                EventName=ChangeHeatPumpControl.SwitchToScada,
                SendTimeUnixMs=int(time.time() * 1000),
                TriggerId=str(uuid.uuid4()),
            )
            self._send_to(self.layout.hp_failsafe_relay, event, from_node)
            self.log(
                f"{from_node.handle} sending SwitchToScada to Hp Failsafe {self.layout.hp_failsafe_relay.handle}"
            )
        except ValidationError as e:
            self.log(f"Tried to change a relay but didn't have the rights: {e}")

    def aquastat_ctrl_switch_to_boiler(self, from_node: Optional[ShNode] = None) -> None:
        """
        Switch Aquastat ctrl from Scada to boiler by de-energizing aquastat_control_relay (8).
        Will log an error and do nothing if not the boss of this relay
        """
        if from_node is None:
            from_node = self.node
        try:
            event = FsmEvent(
                FromHandle=from_node.handle,
                ToHandle=self.layout.aquastat_control_relay.handle,
                EventType=ChangeAquastatControl.enum_name(),
                EventName=ChangeAquastatControl.SwitchToBoiler,
                SendTimeUnixMs=int(time.time() * 1000),
                TriggerId=str(uuid.uuid4()),
            )
            self._send_to(self.layout.aquastat_control_relay, event, from_node)
            self.log(
                f"{from_node.handle} sending SwitchToBoiler to Boiler Ctrl {self.layout.aquastat_control_relay.handle}"
            )
        except ValidationError as e:
            self.log(f"Tried to change a relay but didn't have the rights: {e}")

    def aquastat_ctrl_switch_to_scada(self, from_node: Optional[ShNode] = None) -> None:
        """
        Switch Aquastat ctrl from boiler to Scada by energizing aquastat_control_relay (8).
        Will log an error and do nothing if not the boss of this relay
        """
        if from_node is None:
            from_node = self.node
        try:
            event = FsmEvent(
                FromHandle=from_node.handle,
                ToHandle=self.layout.aquastat_control_relay.handle,
                EventType=ChangeAquastatControl.enum_name(),
                EventName=ChangeAquastatControl.SwitchToScada,
                SendTimeUnixMs=int(time.time() * 1000),
                TriggerId=str(uuid.uuid4()),
            )
            self._send_to(self.layout.aquastat_control_relay, event, from_node)
            self.log(
                f"{from_node.handle} sending SwitchToScada to Aquastat Ctrl {self.layout.aquastat_control_relay.handle}"
            )
        except ValidationError as e:
            self.log(f"Tried to change a relay but didn't have the rights: {e}")

    def turn_off_store_pump(self, command_node: ShNode | None = None) -> None:
        """
        Turn off the store pump by opening (de-energizing) the store pump relay.
        Will log an error and do nothing if not the boss of this relay
        """
        if command_node is None:
            command_node = self.node
        try:
            event = FsmEvent(
                FromHandle=self.node.handle if command_node is None else command_node.handle,
                ToHandle=self.layout.store_pump_relay.handle,
                EventType=ChangeRelayState.enum_name(),
                EventName=ChangeRelayState.OpenRelay,
                SendTimeUnixMs=int(time.time() * 1000),
                TriggerId=str(uuid.uuid4()),
            )
            self._send_to(self.layout.store_pump_relay, event, command_node)
            self.log(
                f"{command_node.handle} sending OpenRelay to StorePump OnOff {self.layout.store_pump_relay.handle}"
            )
        except ValidationError as e:
            self.log(f"Tried to change a relay but didn't have the rights: {e}")

    def turn_on_store_pump(self, command_node:  ShNode | None = None) -> None:
        """
        Turn on the store pump by closing (energizing) the store pump relay.
        Will log an error and do nothing if not the boss of this relay
        """
        if command_node is None:
            command_node = self.node
        try:
            event = FsmEvent(
                FromHandle=command_node.handle,
                ToHandle=self.layout.store_pump_relay.handle,
                EventType=ChangeRelayState.enum_name(),
                EventName=ChangeRelayState.CloseRelay,
                SendTimeUnixMs=int(time.time() * 1000),
                TriggerId=str(uuid.uuid4()),
            )
            self._send_to(self.layout.store_pump_relay, event, command_node)
            self.log(
                f"{self.node.handle if command_node is None else command_node.handle} sending CloseRelay to StorePump OnOff {self.layout.store_pump_relay.handle}"
            )
        except ValidationError as e:
            self.log(f"Tried to change a relay but didn't have the rights: {e}")

    def primary_pump_failsafe_to_hp(self, from_node: Optional[ShNode] = None) -> None:
        """
        Set heat pump to having direct control over primary pump by de-energizing
        primary_pump_failsafe_relay (12).
        Will log an error and do nothing if not the boss of this relay
        """
        if from_node is None:
            from_node = self.node
        try:
            event = FsmEvent(
                FromHandle=from_node.handle,
                ToHandle=self.layout.primary_pump_failsafe.handle,
                EventType=ChangePrimaryPumpControl.enum_name(),
                EventName=ChangePrimaryPumpControl.SwitchToHeatPump,
                SendTimeUnixMs=int(time.time() * 1000),
                TriggerId=str(uuid.uuid4()),
            )
            self._send_to(self.layout.primary_pump_failsafe, event, from_node)
            self.log(
                f"{from_node.handle} sending SwitchToHeatPump to {self.layout.primary_pump_failsafe.handle}"
            )
        except ValidationError as e:
            self.log(f"Tried to change a relay but didn't have the rights: {e}")

    def primary_pump_failsafe_to_scada(self, from_node: Optional[ShNode] = None) -> None:
        """
        Set Scada to having direct control over primary pump by energizing
        primary_pump_failsafe_relay (12).
        Will log an error and do nothing if not the boss of this relay.
        """
        if from_node is None:
            from_node = self.node
        try:
            event = FsmEvent(
                FromHandle=from_node.handle,
                ToHandle=self.layout.primary_pump_failsafe.handle,
                EventType=ChangePrimaryPumpControl.enum_name(),
                EventName=ChangePrimaryPumpControl.SwitchToScada,
                SendTimeUnixMs=int(time.time() * 1000),
                TriggerId=str(uuid.uuid4()),
            )
            self._send_to(self.layout.primary_pump_failsafe, event, from_node)
            self.log(
                f"{self.node.handle if from_node is None else from_node.handle} sending SwitchToHeatPump to {self.layout.primary_pump_failsafe.handle}"
            )
        except ValidationError as e:
            self.log(f"Tried to change a relay but didn't have the rights: {e}")

    def turn_off_primary_pump(self, from_node: Optional[ShNode] = None) -> None:
        """
        Turn off primary pump (if under Scada control) by de-energizing
        primary_pump_scada_ops (11).
        Will log an error and do nothing if not the boss of this relay.
        """
        if from_node is None:
            from_node = self.node
        try:
            event = FsmEvent(
                FromHandle=from_node.handle,
                ToHandle=self.layout.primary_pump_scada_ops.handle,
                EventType=ChangeRelayState.enum_name(),
                EventName=ChangeRelayState.OpenRelay,
                SendTimeUnixMs=int(time.time() * 1000),
                TriggerId=str(uuid.uuid4()),
            )
            self._send_to(self.layout.primary_pump_scada_ops, event, from_node)
            self.log(
                f"{self.node.handle if from_node is None else from_node.handle} sending OpenRelay to {self.layout.primary_pump_scada_ops.handle}"
            )
        except ValidationError as e:
            self.log(f"Tried to change a relay but didn't have the rights: {e}")

    def turn_on_primary_pump(self, from_node: Optional[ShNode] = None) -> None:
        """
        Turn on primary pump (if under Scada control) by energizing
        primary_pump_scada_ops (11).
        Will log an error and do nothing if not the boss of this relay.
        """
        if from_node is None:
            from_node = self.node
        try:
            event = FsmEvent(
                FromHandle=from_node.handle,
                ToHandle=self.layout.primary_pump_scada_ops.handle,
                EventType=ChangeRelayState.enum_name(),
                EventName=ChangeRelayState.CloseRelay,
                SendTimeUnixMs=int(time.time() * 1000),
                TriggerId=str(uuid.uuid4()),
            )
            self._send_to(self.layout.primary_pump_scada_ops, event, from_node)
            self.log(
                f"{self.node.handle if from_node is None else from_node.handle} sending CloseRelay to {self.layout.primary_pump_scada_ops.handle}"
            )
        except ValidationError as e:
            self.log(f"Tried to change a relay but didn't have the rights: {e}")

    def sieg_valve_active(self, trigger_id: str, from_node: Optional[ShNode] = None) -> None:
        """
        Activate the valve controlling how much water is flowing out of the
        Siegenthaler loop. This will result in the flow out beginning to decrease
        if relay 15 is in SendLess position, or beginning to increase if relay 15
        is in the SendMore position. De-energized state
        """
        if from_node is None:
            from_node = self.node
        try:
            event = FsmEvent(
                FromHandle=from_node.handle,
                ToHandle=self.layout.hp_loop_on_off.handle,
                EventType=ChangeRelayState.enum_name(),
                EventName=ChangeRelayState.CloseRelay,
                SendTimeUnixMs=int(time.time() * 1000),
                TriggerId=trigger_id,
            )
            self._send_to(self.layout.hp_loop_on_off, event, from_node)
            self.log(
                f"{from_node.handle} sending CloseRelay to HpLoopOnOff relay {self.layout.hp_loop_on_off.handle}"
            )
        except ValidationError as e:
            self.log(f"Tried to change a relay but didn't have the rights: {e}")

    def sieg_valve_hold(self, trigger_id: str, from_node: Optional[ShNode] = None) -> None:
        """
        Stop sending a signal to move the valve controlling how much water is 
        flowing out of the Siegenthaler loop.  Energized state.
        """
        if from_node is None:
            from_node = self.node
        try:
            event = FsmEvent(
                FromHandle=from_node.handle,
                ToHandle=self.layout.hp_loop_on_off.handle,
                EventType=ChangeRelayState.enum_name(),
                EventName=ChangeRelayState.OpenRelay,
                SendTimeUnixMs=int(time.time() * 1000),
                TriggerId=trigger_id,
            )
            self._send_to(self.layout.hp_loop_on_off, event, from_node)
            self.log(
                f"{from_node.handle} sending OpenRelay to HpLoopOnOff relay {self.layout.hp_loop_on_off.handle}"
            )
        except ValidationError as e:
            self.log(f"Tried to change a relay but didn't have the rights: {e}")

    def change_to_hp_keep_less(self, trigger_id: str, from_node: Optional[ShNode] = None) -> None:
        """
        Sets the Keep/Send relay so that if relay 14 is On, the Siegenthaler
        valve moves towards sending MORE water out of the Siegenthaler loop (SendMore)
        """
        if from_node is None:
            from_node = self.node
        try:
            event = FsmEvent(
                FromHandle=from_node.handle,
                ToHandle=self.layout.hp_loop_keep_send.handle,
                EventType=ChangeKeepSend.enum_name(),
                EventName=ChangeKeepSend.ChangeToKeepLess,
                SendTimeUnixMs=int(time.time() * 1000),
                TriggerId=trigger_id,
            )
            self._send_to(self.layout.hp_loop_keep_send, event, from_node)
            self.log(
                f"{from_node.handle} sending SendMore to HpLoopKeepSend relay {self.layout.hp_loop_keep_send.handle}"
            )
        except ValidationError as e:
            self.log(f"Tried to change a relay but didn't have the rights: {e}")

    def change_to_hp_keep_more(self, trigger_id: str, from_node: Optional[ShNode] = None) -> None:
        """
        Sets the Keep/Send relay so that if relay 15 is On, the Siegenthaler
        valve moves towards sending LESS water out of the Siegenthaler loop (SendLess)
        """
        if from_node is None:
            from_node = self.node
        try:
            event = FsmEvent(
                FromHandle=from_node.handle,
                ToHandle=self.layout.hp_loop_keep_send.handle,
                EventType=ChangeKeepSend.enum_name(),
                EventName=ChangeKeepSend.ChangeToKeepMore,
                SendTimeUnixMs=int(time.time() * 1000),
                TriggerId=trigger_id,
            )
            self._send_to(self.layout.hp_loop_keep_send, event, from_node)
            self.log(
                f"{from_node.handle} sending SendLessto HpLoopKeepSend relay {self.layout.hp_loop_keep_send.handle}"
            )
        except ValidationError as e:
            self.log(f"Tried to change a relay but didn't have the rights: {e}")

    def set_010_defaults(self, command_node: ShNode | None = None) -> None:
        """
        Sets default 0-10V values for those actuators that are direct reports
        of the h.n (home alone normal node).
        """
        if command_node is None:
            command_node = self.node

        commanded_010s = {
            node
            for node in self.my_actuators()
            if node.ActorClass == ActorClass.ZeroTenOutputer and
            self.the_boss_of(node) == command_node
        }

        for dfr_node in commanded_010s:
            level = zero_ten_power_on_volts_times_ten(self.ops, dfr_node.name)
            self.set_010_level(dfr_node, level, command_node=command_node)

    def set_010_level(
        self, dfr_node: ShNode, volts_times_ten: int, command_node: ShNode | None = None
    ) -> None:
        """
        Dispatches one 0-10V level to an output from the command node: the
        wire source and the FromHandle both name it, which is what the
        output checks before it takes a dispatch.
        """
        if command_node is None:
            command_node = self.node
        self._send_to(
            dst=dfr_node,
            payload=AnalogDispatch(
                FromGNodeAlias=self.layout.scada_g_node_alias,
                FromHandle=command_node.handle,
                ToHandle=dfr_node.handle,
                AboutName=dfr_node.Name,
                Value=volts_times_ten,
                TriggerId=str(uuid.uuid4()),
                UnixTimeMs=int(time.time() * 1000),
            ),
            src=command_node,
        )
        self.log(f"Just set {dfr_node.handle} to {volts_times_ten} from {command_node.handle} ")

    @property
    def sieg_loop(self) -> ShNode:
        return self.required_node(House0NodeNames.sieg_loop)

    @property
    def dist_010v(self) -> ShNode:
        return self.layout.dist_010v

    @property
    def store_010v(self) -> ShNode:
        return self.layout.store_010v

    @property
    def primary_010v(self) -> ShNode:
        return self.layout.primary_010v

    def discharging_store(self) -> bool:
        """
        Returns True if the system is actively discharging the store:
        - the charge/discharge relay is set to DischargingStore
        - and the store pump is moving water above threshold
        """
        relay_state: SingleMachineState | None = self.data.latest_machine_state.get(
            self.layout.store_charge_discharge_relay.name
        )

        if relay_state is None or relay_state.State != StoreFlowRelay.DischargingStore:
            return False

        store_flow = self.data.latest_value(HCN.store_flow) or 0

        return store_flow > self.PUMP_FLOW_GPM_THRESHOLD * 100

    def flowing_from_hp_to_house(self) -> bool:
        """
        Returns True if the water is flowing from heat pump to buffer/dist

        Conditions:
        - charge/discharge relay is set to DischargingStore
        - primary pump is moving water above threshold
        - Store is not being charged
        """
        relay_state: SingleMachineState | None = self.data.latest_machine_state.get(
            self.layout.store_charge_discharge_relay.name
        )
        if relay_state is None or relay_state.State != StoreFlowRelay.DischargingStore:
            return False

        primary_flow = self.data.latest_value(HCN.primary_flow) or 0
        return primary_flow > self.PUMP_FLOW_GPM_THRESHOLD * 100

    def hp_in_defrost(self) -> bool:
        """True when the draw the signature watches is under the defrost
        line for the unit the layout's hp-odu component names. A draw that
        is not live answers from its last real reading, so a meter lost
        during a defrost does not end the defrost. False without a known
        line, or for a draw never read."""
        signature = DEFROST_SIGNATURES.get(self.layout.node(HSNN.hp_odu).component.gt.DeviceType)
        if signature is None:
            return False
        idu = self.hp_idu_pwr_w()
        if idu is None:
            idu = self.data.last_real_value(HCN.hp_idu_pwr)
        if signature.draw == "idu":
            return idu is not None and idu < signature.max_w
        odu = self.hp_odu_pwr_w()
        if odu is None:
            odu = self.data.last_real_value(HCN.hp_odu_pwr)
        return idu is not None and odu is not None and idu + odu < signature.max_w

    def is_buffer_full(self, all_tanks_leaf_ally: bool = False) -> bool:
        """
        Returns True if the buffer is considered thermally full relative to
        near-term heating requirements.

        For the all-tanks leaf ally with KeepBufferEmpty, full is judged at the
        top of the buffer instead (is_low_buffer_full).

        Prefers the coldest buffer layer (depth3) as the authoritative signal.
        If unavailable, may infer buffer fullness from proxy temperatures
        (e.g. buffer cold pipe or store cold pipe while discharging), emitting
        an informational glitch when doing so.
        """
        if (
            all_tanks_leaf_ally
            and self.ops.FamilyParams.KeepBufferEmpty
            and (
                HCN.buffer.depth1 in self.data.latest_temperatures_f
                or HCN.buffer.depth2 in self.data.latest_temperatures_f
            )
        ):
            return self.is_low_buffer_full()

        used_proxy: bool = True

        if HCN.buffer.depth3 in self.data.latest_temperatures_f:
            buffer_full_ch = HCN.buffer.depth3
            used_proxy = False
        elif HCN.buffer_cold_pipe in self.data.latest_temperatures_f:  # Note: often not even installed
            buffer_full_ch = HCN.buffer_cold_pipe

        elif (
            self.discharging_store()
            and HCN.store_cold_pipe in self.data.latest_temperatures_f
        ):
            buffer_full_ch = HCN.store_cold_pipe
        elif (
            self.flowing_from_hp_to_house()
            and HCN.hp_ewt in self.data.latest_temperatures_f
        ):
            buffer_full_ch = HCN.hp_ewt
        else:
            return False

        if used_proxy:
            self.send_info(
                summary="Buffer full inferred from proxy temperature",
                details=(
                    f"{HCN.buffer.depth3} unavailable; using {buffer_full_ch} "
                    "to infer buffer-full state."
                ),
            )

        if self.heating_forecast is None:
            max_buffer = self.ops.HeatingCurve.MaxEwtF
            max_rswt = 0
        else:
            max_rswt = round(near_term_rswt_f(self.heating_forecast), 1)
            max_buffer = min(max_rswt, self.ops.HeatingCurve.MaxEwtF)

        buffer_full_ch_temp = self.data.latest_temperatures_f[buffer_full_ch]
        if buffer_full_ch_temp > max_buffer:
            self.log(
                f"Buffer full ({buffer_full_ch}: {buffer_full_ch_temp} > {max_buffer} F), RSWT is {max_rswt} F"
            )
            return True
        else:
            self.log(
                f"Buffer not full ({buffer_full_ch}: {buffer_full_ch_temp} <= {max_buffer} F), RSWT is {max_rswt} F"
            )
            return False

    def is_low_buffer_full(self) -> bool:
        """
        Returns True if a buffer kept near empty (KeepBufferEmpty) has enough
        hot water at its top: depth1 is LOW_BUFFER_MARGIN_F above the near-term
        RSWT, or depth2 has reached the near-term RSWT. The second condition
        ends the charge when the store is at about RSWT, too cold to bring
        depth1 over its threshold.
        """
        max_ewt_f = self.ops.HeatingCurve.MaxEwtF
        if self.heating_forecast is None:
            depth1_full_f = depth2_full_f = max_ewt_f
        else:
            max_rswt = round(near_term_rswt_f(self.heating_forecast), 1)
            depth1_full_f = min(max_rswt + self.LOW_BUFFER_MARGIN_F, max_ewt_f)
            depth2_full_f = min(max_rswt, max_ewt_f)

        depth1_f = self.data.latest_temperatures_f.get(HCN.buffer.depth1)
        depth2_f = self.data.latest_temperatures_f.get(HCN.buffer.depth2)
        full = (depth1_f is not None and depth1_f > depth1_full_f) or (
            depth2_f is not None and depth2_f >= depth2_full_f
        )
        self.log(
            f"Low buffer {'full' if full else 'not full'} ({HCN.buffer.depth1}: {depth1_f} F, full above "
            f"{depth1_full_f} F; {HCN.buffer.depth2}: {depth2_f} F, full at {depth2_full_f} F)"
        )
        return full

    def is_buffer_charge_limited(self) -> bool:
        """
        Returns True if the buffer cannot accept more heat without exceeding MaxEwtF.
        This is a physical limit.
        """
        if HCN.hp_ewt in self.data.latest_temperatures_f and self.flowing_from_hp_to_house():
            channel_used = HCN.hp_ewt
        elif HCN.buffer_cold_pipe in self.data.latest_temperatures_f:
            channel_used = HCN.buffer_cold_pipe
        elif HCN.buffer.depth3 in self.data.latest_temperatures_f:
            channel_used = HCN.buffer.depth3
        else:
            return False

        if self.data.latest_temperatures_f[channel_used] >= self.ops.HeatingCurve.MaxEwtF:
            self.log(f"{channel_used}: {self.data.latest_temperatures_f[channel_used]} F >= {self.ops.HeatingCurve.MaxEwtF} F")
            return True
        else:
            self.log(f"{channel_used}: {self.data.latest_temperatures_f[channel_used]} F < {self.ops.HeatingCurve.MaxEwtF} F")
            return False

    def store_top_channel(self) -> Optional[str]:
        """The best available channel for the top of the store, or None."""
        tanks = self.layout.store_tanks
        if tanks and tanks[min(tanks)].depth1 in self.data.latest_temperatures_f:
            return tanks[min(tanks)].depth1
        if HCN.store_hot_pipe in self.data.latest_temperatures_f:
            return HCN.store_hot_pipe
        if HCN.buffer_hot_pipe in self.data.latest_temperatures_f:
            return HCN.buffer_hot_pipe
        return None

    def low_buffer_at_store_top(self, buffer_channel: str) -> bool:
        """
        Returns True if the buffer is kept near empty (KeepBufferEmpty) and the
        given buffer layer is about as warm as the top of the store, or warmer.

        A store whose top is under the near-term RSWT never makes the buffer
        full, and discharging on would only mix the store. The leaf ally stops
        discharging when this holds at depth2, and does not start while it holds
        at depth1, so the buffer drains by a layer in between.

        Only for the heat pump off: with it on, the buffer is not limited by
        the store. Returns False if either temperature is unavailable.
        """
        if not self.ops.FamilyParams.KeepBufferEmpty:
            return False
        store_top = self.store_top_channel()
        if store_top is None or buffer_channel not in self.data.latest_temperatures_f:
            return False
        buffer_f = self.data.latest_temperatures_f[buffer_channel]
        store_top_f = self.data.latest_temperatures_f[store_top]
        if buffer_f < store_top_f - self.LOW_BUFFER_STORE_MARGIN_F:
            return False
        self.log(f"Low buffer as warm as the store can make it ({buffer_channel}: {buffer_f} F, {store_top}: {store_top_f} F)")
        return True

    def is_storage_colder_than_buffer(self, min_delta_f: float = 5.4, all_tanks_leaf_ally: bool = False) -> bool:
        """
        Returns True if the top of the storage is at least `min_delta_f` colder
        than the top of the buffer.
        If all_tanks_leaf_ally is True, uses the depth3 layer of the buffer instead.

        Pure physical predicate:
        - Returns False if required temperatures are unavailable
        """
        # --- Determine buffer top ---
        if HCN.buffer.depth1 in self.data.latest_temperatures_f:
            buffer_top = HCN.buffer.depth1
        elif HCN.buffer.depth2 in self.data.latest_temperatures_f:
            buffer_top = HCN.buffer.depth2
        elif HCN.buffer.depth3 in self.data.latest_temperatures_f:
            buffer_top = HCN.buffer.depth3
        elif HCN.buffer_cold_pipe in self.data.latest_temperatures_f:
            buffer_top = HCN.buffer_cold_pipe
        elif not all_tanks_leaf_ally or not self.ops.FamilyParams.KeepBufferFull:
            return False

        tank_top = self.store_top_channel()
        if tank_top is None:
            return False

        # --- Determine buffer bottom ---
        if all_tanks_leaf_ally and self.ops.FamilyParams.KeepBufferFull:
            if HCN.buffer.depth3 in self.data.latest_temperatures_f:
                buffer_bottom = HCN.buffer.depth3
            elif HCN.buffer.depth2 in self.data.latest_temperatures_f:
                buffer_bottom = HCN.buffer.depth2
            elif HCN.buffer.depth1 in self.data.latest_temperatures_f:
                buffer_bottom = HCN.buffer.depth1
            else:
                return False
            return self.data.latest_temperatures_f[buffer_bottom] > self.data.latest_temperatures_f[tank_top]

        return self.data.latest_temperatures_f[buffer_top] > self.data.latest_temperatures_f[tank_top] + min_delta_f

    @property
    def required_kwh(self) -> float:
        """
        Latest required thermal energy in kWh, derived from SCADA channel.
        Returns 0 if not yet available.
        """
        val = self.data.latest_value(HCN.required_energy, 0)
        if val is None:
            val = 0
        return  val / 1000

    def missing_buffer_temperatures(self) -> list[str]:
        """The buffer channels the raw Fahrenheit snapshot does not have,
        sorted; empty when the buffer is available."""
        return sorted(set(HCN.buffer.effective) - set(self.data.latest_temperatures_f))

    def hp_idu_pwr_w(self) -> Optional[float]:
        """Returns the latest Heat Pump indoor unit power in Watts, or None
        if the channel is not live"""
        if not self.channel_is_live(HCN.hp_idu_pwr):
            return None
        return self.data.latest_value(HCN.hp_idu_pwr)

    def hp_odu_pwr_w(self) -> Optional[float]:
        """Returns the latest Heat Pump outdoor unit power in Watts, or None
        if the channel is not live"""
        if not self.channel_is_live(HCN.hp_odu_pwr):
            return None
        return self.data.latest_value(HCN.hp_odu_pwr)

    def total_hp_pwr_w(self) -> Optional[float]:
        """Returns the latest Heat Pump total power in Watts, or None
        if it does not exist"""
        idu_pwr = self.hp_idu_pwr_w()
        odu_pwr = self.hp_odu_pwr_w()
        if idu_pwr is None or odu_pwr is None:
            return None
        return idu_pwr + odu_pwr

    def buffer_fresh(self) -> bool:
        return buffer_fresh(self.data, self.layout)
