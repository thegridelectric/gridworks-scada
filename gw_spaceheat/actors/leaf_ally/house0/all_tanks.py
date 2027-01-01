import asyncio
import time
import uuid
from typing import List, Sequence, Optional

from gwproactor import MonitoredName
from gwproactor.message import PatInternalWatchdogMessage
from gwproto import Message
from gwsproto.data_classes.sh_node import ShNode

from gwsproto.enums import ActorClass, FsmReportType, RelayClosedOrOpen
from gwsproto.named_types import FsmAtomicReport, FsmFullReport
from result import Ok, Result
from transitions import Machine

from actors.hydronic.house0 import House0Hydronic
from scada_app_interface import ScadaAppInterface
from gwsproto.enums import  (
LeafAllyAllTanksState, LeafAllyAllTanksEvent,
)
from gwsproto.named_types import (
    GoDormant,
    SingleMachineState, SlowContractHeartbeat, SlowDispatchContract, 
    SuitUp
)
from gwsproto.names.core.node_names import CoreNodeNames
from gwsproto.names.hydronic_spaceheat.channel_names import HydronicSpaceheatChannelNames as HCN
from actors.procedural.dist_pump_doctor import DistPumpDoctor
from actors.procedural.dist_pump_monitor import DistPumpMonitor
from actors.procedural.store_pump_doctor import StorePumpDoctor
from actors.procedural.store_pump_monitor import StorePumpMonitor

class AllTanksLeafAlly(House0Hydronic):
    MAIN_LOOP_SLEEP_SECONDS = 60
    DEFROST_TIMEOUT_MINUTES = 20
    STORE_DEFROST_DETECTION_MINUTES = 10

    states = LeafAllyAllTanksState.values()
    # Uses LeafAllyAllTanksEvent as transitions
    transitions = (
        [
        # Initializing
        {"trigger": "NoElecBufferEmpty", "source": "Initializing", "dest": "HpOffStoreDischarge"},
        {"trigger": "NoElecBufferFull", "source": "Initializing", "dest": "HpOffStoreOff"},
        {"trigger": "ElecBufferEmpty", "source": "Initializing", "dest": "HpOnStoreOff"},
        {"trigger": "ElecBufferFull", "source": "Initializing", "dest": "HpOnStoreOff"},
        # 1 Starting at: HP on, Store off ============= HP -> buffer
        {"trigger": "ElecBufferFull", "source": "HpOnStoreOff", "dest": "HpOnStoreCharge"},
        {"trigger": "NoMoreElec", "source": "HpOnStoreOff", "dest": "HpOffStoreOff"},
        # 2 Starting at: HP on, Store charging ======== HP -> storage
        {"trigger": "ElecBufferEmpty", "source": "HpOnStoreCharge", "dest": "HpOnStoreOff"},
        {"trigger": "NoMoreElec", "source": "HpOnStoreCharge", "dest": "HpOffStoreOff"},
        {"trigger": "DefrostDetected", "source": "HpOnStoreCharge", "dest": "HpOnStoreOff"},
        # 3 Starting at: HP off, Store off ============ idle
        {"trigger": "NoElecBufferEmpty", "source": "HpOffStoreOff", "dest": "HpOffStoreDischarge"},
        {"trigger": "ElecBufferEmpty", "source": "HpOffStoreOff", "dest": "HpOnStoreOff"},
        {"trigger": "ElecBufferFull", "source": "HpOffStoreOff", "dest": "HpOnStoreOff"},
        # 4 Starting at: Hp off, Store discharging ==== Storage -> buffer
        {"trigger": "NoElecBufferFull", "source": "HpOffStoreDischarge", "dest": "HpOffStoreOff"},
        {"trigger": "NoElecStorageColderThanBuffer", "source": "HpOffStoreDischarge", "dest": "HpOffStoreOff"},
        {"trigger": "ElecBufferEmpty", "source": "HpOffStoreDischarge", "dest": "HpOnStoreOff"},
        {"trigger": "ElecBufferFull", "source": "HpOffStoreDischarge", "dest": "HpOnStoreOff"},
        # 5 Oil boiler on during onpeak
    ] + [
        {"trigger": "StartNonElectricBackup", "source": state, "dest": "HpOffNonElectricBackup"}
        for state in states if state not in  ["Dormant", "HpOffNonElectricBackup"]
    ] + [
        {"trigger":"StopNonElectricBackup", "source": "HpOffNonElectricBackup", "dest": "Initializing"}
        # Going dormant and waking up
    ] + [
        {"trigger": "GoDormant", "source": state, "dest": "Dormant"} for state in states if state != "Dormant"
    ] + [
        {"trigger":"WakeUp", "source": "Dormant", "dest": "Initializing"}
    ] 
    )

    def __init__(self, name: str, services: ScadaAppInterface):
        super().__init__(name, services)
        self._stop_requested: bool = False
        # Temperatures
        # State machine
        self.machine = Machine(
            model=self,
            states=AllTanksLeafAlly.states,
            transitions=AllTanksLeafAlly.transitions,
            initial=LeafAllyAllTanksState.Dormant,
            send_event=True,
        )     
        self.state: LeafAllyAllTanksState = LeafAllyAllTanksState.Dormant
        self.initialize_task: Optional[asyncio.Task] = None
        self.prev_state: LeafAllyAllTanksState = LeafAllyAllTanksState.Dormant 

        self.dist_pump_doctor = DistPumpDoctor(host=self)
        self.dist_pump_monitor = DistPumpMonitor(
            host=self,
            doctor=self.dist_pump_doctor,
        )
        self.store_pump_doctor = StorePumpDoctor(host=self)
        self.store_pump_monitor = StorePumpMonitor(
            host=self,
            doctor=self.store_pump_doctor,
        )
        self.time_hp_turned_on = None
        self.storage_declared_full = False
        self.storage_full_since = 0
        self.both_buffer_and_storage_full_since = 0
        self.defrost_detected_since = None
        self.time_started_charging_store = None

    @property
    def command_node(self) -> ShNode:
        """
        top of command tree

        This is used by procedural, non-transactive interrupts.
        Always returns an ShNode, even if authority is degraded.
        """
        return self.node
    
    @property
    def remaining_watthours(self) -> Optional[int]:
        return self.services.scada.contract_handler.remaining_watthours
    
    @property
    def contract_hb(self) -> Optional[SlowContractHeartbeat]:
        return self.services.scada.contract_handler.latest_scada_hb

    def start(self) -> None:
        self._send_to(
            self.primary_scada,
            SingleMachineState(
                MachineHandle=self.node.handle,
                StateEnum=LeafAllyAllTanksState.enum_name(),
                State=self.state,
                UnixMs=int(time.time() * 1000),
            ),
        )
        self.services.add_task(
            asyncio.create_task(self.main(), name="LeafAlly keepalive")
        )

    def stop(self) -> None:
        self._stop_requested = True
        
    async def join(self):
        ...

    def process_message(self, message: Message) -> Result[bool, BaseException]:
        from_node = self.layout.node(message.Header.Src, None)
        match message.Payload:
            case GoDormant():
                if self.state != LeafAllyAllTanksState.Dormant:
                    self.cancel_initialize()
                    # GoDormant: AnyOther -> Dormant ...
                    self.trigger_event(LeafAllyAllTanksEvent.GoDormant)
                    self.log("Going dormant")
            case SlowDispatchContract(): # WakeUp
                self.process_slow_dispatch_contract(from_node, message.Payload)
        return Ok(True)
    
    def process_slow_dispatch_contract(self, from_node, contract: SlowDispatchContract) -> None:
        """ Used to start new contracts and/or to wake up"""
        self.log("Processing SlowDispatchContract!")
        if from_node != self.primary_scada:
            raise Exception("contract should come from scada!")
        self.alert_if_onpeak_contract(contract)

        if self.state == LeafAllyAllTanksState.Dormant:
            self.log("Got a slow dispatch contract ... waking up")
            self.wake_up()
            
        if contract.OilBoilerOn:
            if self.state != LeafAllyAllTanksState.HpOffNonElectricBackup:
                self.log("SlowDispatchContract: OilBoilerOn")
                self.trigger_event(LeafAllyAllTanksEvent.StartNonElectricBackup)
            else:
                self.log(f"Received contract w OilBoilerOn. Already in {self.state} so ignoring")
        else:
            if self.state == LeafAllyAllTanksState.HpOffNonElectricBackup:
                self.trigger_event(LeafAllyAllTanksEvent.StopNonElectricBackup)  # back to Initializing
                self.spawn_initialize()
            if self.state == LeafAllyAllTanksState.Initializing:
                return  # initialize judges once the inputs are in
            self.engage_brain()
    
    def trigger_event(self, event: LeafAllyAllTanksEvent) -> None:
        now_ms = int(time.time() * 1000)
        self.prev_state = self.state
        self.trigger(event)
        self.log(f"{event}: {self.prev_state} -> {self.state}")
        self._send_to(
            self.primary_scada,
            SingleMachineState(
                MachineHandle=self.node.handle,
                StateEnum=LeafAllyAllTanksState.enum_name(),
                State=self.state,
                UnixMs=now_ms,
            ),
        )

        # Could update this to receive back reports from the relays and
        # add them to the report.
        trigger_id = str(uuid.uuid4())
        self._send_to(
            self.primary_scada,
            FsmFullReport(
                FromName=self.name,
                TriggerId=trigger_id,
                AtomicList=[
                    FsmAtomicReport(
                        MachineHandle=self.node.handle,
                        StateEnum=LeafAllyAllTanksState.enum_name(),
                        ReportType=FsmReportType.Event,
                        EventEnum=LeafAllyAllTanksEvent.enum_name(),
                        Event=event,
                        FromState=self.prev_state,
                        ToState=self.state,
                        UnixTimeMs=now_ms,
                        TriggerId=trigger_id,
                    )
                ],
            ),
        )
        self.update_relays()

    @property
    def monitored_names(self) -> Sequence[MonitoredName]:
        return [MonitoredName(self.name, self.MAIN_LOOP_SLEEP_SECONDS * 2.1)]

    def wake_up(self) -> None:
        """SuitUp to the scada (it is taking control), Dormant -> Initializing,
        then the actuators. The scada answered the offer; the ally has
        nothing to decide about data."""
        self.log("Waking up")
        self._send_to(self.primary_scada, SuitUp(ToNode=CoreNodeNames.primary_scada, FromNode=self.name))

        #  Dormant -> Initializing
        self.trigger_event(LeafAllyAllTanksEvent.WakeUp) # Dormant -> Initializing
        self.initialize_actuators()
        self.spawn_initialize()

    def spawn_initialize(self) -> None:
        """One judgment task per entry into Initializing, kept on the ally
        and cancelled before it is replaced. Not services.add_task: the
        proactor joins only the tasks it holds at start, so a task added
        later would never be joined and its exception would be lost."""
        self.cancel_initialize()
        self.initialize_task = asyncio.create_task(self.initialize(), name="leaf ally initialize")
        self.initialize_task.add_done_callback(self.initialize_done)

    def cancel_initialize(self) -> None:
        if self.initialize_task is not None and not self.initialize_task.done():
            self.initialize_task.cancel()
        self.initialize_task = None

    def initialize_done(self, task: asyncio.Task) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self.log(f"initialize failed: {exc!r}")
            self.send_error("leaf-ally-initialize-failed", repr(exc))

    async def initialize(self) -> None:
        """The ally's only Initializing judgment: once the first heating
        forecast and the first fresh buffer are in, and the ally is still
        Initializing, judge."""
        await self.data.first_forecast.wait()
        await self.data.buffer_fresh_once.wait()
        if self.state != LeafAllyAllTanksState.Initializing:
            return
        self.engage_brain()

    def engage_brain(self) -> None:
        self.log(f"State: {self.state}")
        if self.state not in [LeafAllyAllTanksState.Dormant, 
                              LeafAllyAllTanksState.HpOffNonElectricBackup]:
            if self.state == LeafAllyAllTanksState.Initializing:
                if self.data.heating_forecast is None:
                    self.send_warning(
                        "judged-without-forecast",
                        f"engage_brain in {self.state} with no heating forecast; initialize awaits it",
                    )
                    return
                if self.buffer_fresh():
                    if self.hp_should_be_off():
                        if (
                            self.is_buffer_empty(all_tanks_leaf_ally=True)
                            and not self.is_storage_colder_than_buffer(all_tanks_leaf_ally=True)
                            and not self.low_buffer_at_store_top(HCN.buffer.depth1)
                        ):
                            self.trigger_event(LeafAllyAllTanksEvent.NoElecBufferEmpty)
                        else:
                            self.trigger_event(LeafAllyAllTanksEvent.NoElecBufferFull)
                    else:
                        if self.is_buffer_empty(all_tanks_leaf_ally=True) or self.is_storage_full():
                            self.trigger_event(LeafAllyAllTanksEvent.ElecBufferEmpty)
                        else:
                            self.trigger_event(LeafAllyAllTanksEvent.ElecBufferFull)
                else:
                    self.log("Buffer temperatures not available; staying in Initializing")
                    if self.hp_should_be_off():
                        self.turn_off_hp()

            # 1
            elif self.state == LeafAllyAllTanksState.HpOnStoreOff:
                if self.hp_should_be_off():
                    self.trigger_event(LeafAllyAllTanksEvent.NoMoreElec)
                elif self.is_buffer_full(all_tanks_leaf_ally=True) and not self.is_storage_full():
                    if self.is_buffer_charge_limited():
                        self.trigger_event(LeafAllyAllTanksEvent.ElecBufferFull)
                    else:
                        # Heat pump is ramping up
                        if time.time() - self.time_hp_turned_on < self.ops.HpTurnOnMinutes*60:
                            self.log(f"HP warmup: {round((time.time() - self.time_hp_turned_on)/60, 1)} out of {self.ops.HpTurnOnMinutes} min")
                        # Heat pump is in defrost
                        elif self.hp_in_defrost():
                            if self.defrost_detected_since is None:
                                self.defrost_detected_since = int(time.time())
                            if time.time() - self.defrost_detected_since < self.DEFROST_TIMEOUT_MINUTES*60:
                                self.log("In defrost, waiting before charging store")
                            else:
                                self.log("In defrost but timeout reached, switch to charging store")
                                self.defrost_detected_since = None
                                self.trigger_event(LeafAllyAllTanksEvent.ElecBufferFull)
                        # None of the above
                        else:
                            self.defrost_detected_since = None
                            self.trigger_event(LeafAllyAllTanksEvent.ElecBufferFull)

                elif self.is_buffer_charge_limited():
                    if not self.storage_declared_full or time.time()-self.storage_full_since>15*60:
                        self.trigger_event(LeafAllyAllTanksEvent.ElecBufferFull)
                    if self.storage_declared_full and time.time()-self.storage_full_since<15*60:
                        self.log("Both storage and buffer are as full as can be")
                        self.trigger_event(LeafAllyAllTanksEvent.NoMoreElec)
                        self.both_buffer_and_storage_full_since = int(time.time())
                        self.send_warning(
                            summary="Buffer and storage are full, could not heat as much as contract requires", 
                            details=f"Remaining energy: {self.remaining_watthours} Wh", 
                        )
                        # TODO: send message to Ltn saying the EnergyInstruction will be violated

            # 2
            elif self.state == LeafAllyAllTanksState.HpOnStoreCharge:
                if self.hp_should_be_off():
                    self.trigger_event(LeafAllyAllTanksEvent.NoMoreElec)
                elif self.hp_in_defrost():
                    if time.time() - self.time_started_charging_store > self.STORE_DEFROST_DETECTION_MINUTES*60:
                        self.defrost_detected_since = int(time.time())
                        self.trigger_event(LeafAllyAllTanksEvent.DefrostDetected)
                    else:
                        self.log(f"Just started charging store (first {self.STORE_DEFROST_DETECTION_MINUTES} minutes), not yet detecting defrosts")     
                elif self.is_buffer_empty(all_tanks_leaf_ally=True) or self.is_storage_full():
                    self.trigger_event(LeafAllyAllTanksEvent.ElecBufferEmpty)

            # 3
            elif self.state == LeafAllyAllTanksState.HpOffStoreOff:
                if self.hp_should_be_off():
                    if (
                        self.is_buffer_empty(all_tanks_leaf_ally=True)
                        and not self.is_storage_colder_than_buffer(all_tanks_leaf_ally=True)
                        and not self.low_buffer_at_store_top(HCN.buffer.depth1)
                    ):
                        self.trigger_event(LeafAllyAllTanksEvent.NoElecBufferEmpty)
                else:
                    if time.time()-self.both_buffer_and_storage_full_since>15*60:
                        self.trigger_event(LeafAllyAllTanksEvent.ElecBufferEmpty)
                    elif not self.is_storage_full():
                        self.trigger_event(LeafAllyAllTanksEvent.ElecBufferFull)

            # 4
            elif self.state == LeafAllyAllTanksState.HpOffStoreDischarge:
                if self.hp_should_be_off():
                    if (
                        self.is_buffer_full(all_tanks_leaf_ally=True)
                        or self.is_storage_colder_than_buffer(all_tanks_leaf_ally=True)
                        or self.low_buffer_at_store_top(HCN.buffer.depth2)
                    ):
                        self.trigger_event(LeafAllyAllTanksEvent.NoElecBufferFull)
                else:
                    if self.is_buffer_empty(all_tanks_leaf_ally=True) or self.is_storage_full():
                        self.trigger_event(LeafAllyAllTanksEvent.ElecBufferEmpty)
                    else:
                        self.trigger_event(LeafAllyAllTanksEvent.ElecBufferFull)

    async def main(self):
        await asyncio.sleep(2)
        while not self._stop_requested:
            self._send(PatInternalWatchdogMessage(src=self.name))
            self.clear_onpeak_glitch_if_offpeak()

            if self.state == LeafAllyAllTanksState.Dormant:
                await asyncio.sleep(self.MAIN_LOOP_SLEEP_SECONDS)
                continue

            # Verify distribution pump health; initiate recovery if needed
            if self.dist_pump_monitor.needs_recovery():
                await self.dist_pump_doctor.run()

            # Verify store pump health; initiate recovery if needed
            if self.store_pump_monitor.needs_recovery():
                await self.store_pump_doctor.run()

            if self.state != LeafAllyAllTanksState.Initializing:  # initialize judges there
                self.engage_brain()
            elif self.is_onpeak():  # on-peak can open while initialize awaits its inputs
                self.turn_off_hp()
            await asyncio.sleep(self.MAIN_LOOP_SLEEP_SECONDS)

    def update_relays(self) -> None:
        self.log(f"update_relays with previous_state {self.prev_state} and state {self.state}")
        if self.state == LeafAllyAllTanksState.Dormant:
            return
        if self.state == LeafAllyAllTanksState.Initializing:
            if self.hp_should_be_off():
                self.turn_off_hp()
            return

        if self.prev_state == LeafAllyAllTanksState.HpOffNonElectricBackup:
            self.hp_failsafe_switch_to_scada()
            self.aquastat_ctrl_switch_to_scada()
        if "HpOn" not in self.prev_state and "HpOn" in self.state:
            self.turn_on_hp()
            self.time_hp_turned_on = time.time()
        if "HpOff" not in self.prev_state and "HpOff" in self.state:
            self.turn_off_hp()
            self.time_hp_turned_on = None
        if "StoreDischarge" in self.state:
            self.turn_on_store_pump()
        else:
            self.turn_off_store_pump()  
        if "StoreCharge" in self.state:
            self.valved_to_charge_store()
        else:
            self.valved_to_discharge_store()
        if self.state == LeafAllyAllTanksState.HpOffNonElectricBackup.value:
            self.hp_failsafe_switch_to_aquastat()
            self.aquastat_ctrl_switch_to_boiler()
        else:
            self.hp_failsafe_switch_to_scada()
            self.aquastat_ctrl_switch_to_scada()
        if "HpOnStoreOff" in self.prev_state and "HpOnStoreCharge" in self.state:
            self.log("Store was off and is now charging")
            self.time_started_charging_store = time.time()
        else:
            self.time_started_charging_store = None

    def initialize_actuators(self):
        """
          - de-energizes all non-critical relays directly reporting to aa
          - sets 0-10V outputs to defaults

        """
        my_relays =  {
            relay
            for relay in self.my_actuators()
            if relay.ActorClass == ActorClass.Relay and self.the_boss_of(relay) == self.node
        }

        keep = {
            self.layout.store_charge_discharge_relay,  # keep as it was
            self.layout.hp_failsafe_relay,
            self.layout.hp_scada_ops_relay,  # keep as it was unless on peak
            self.layout.aquastat_control_relay,  # de-energized turns on the oil boiler
        }
        if self.layout.has_sieg_loop:
            # de-energized keeps telling the hp loop valve to change
            keep.add(self.layout.hp_loop_on_off)
        target_relays: List[ShNode] = list(my_relays - keep)
        target_relays.sort(key=lambda x: x.Name)
        self.log("Initializing actuators")
        self.log("de-energizing most relays")
        for relay in target_relays:
            try:
                self.de_energize(relay)
            except Exception as e:
                self.log(f"Trouble de energizing {relay}: {e}")

        self.log("Taking care of relays with default energized positions")
        self.hp_failsafe_switch_to_scada()
        self.aquastat_ctrl_switch_to_scada()
        if self.hp_should_be_off():
            self.turn_off_hp()
        try:
            self.set_010_defaults()
        except ValueError as e:
            self.log(f"Trouble with set_010_defaults: {e}")

    def hp_should_be_off(self) -> bool:
        """Always off on-peak, whatever the contract asks for. Otherwise off
        once the contract's energy is used, except to avoid a needless stop
        near the end of a contract."""
        if self.is_onpeak():
            if self.remaining_watthours:
                self.log(f"On-peak: heat pump stays off with {self.remaining_watthours} Wh left in the contract")
            return True

        if self.remaining_watthours:
            if self.remaining_watthours > 0:
                return False
        
        if self.layout.hp_scada_ops_relay.name in self.data.latest_machine_state.keys():
            scada_relay_state = self.data.latest_machine_state[self.layout.hp_scada_ops_relay.name].State
            
            if scada_relay_state == RelayClosedOrOpen.RelayClosed:
                # If the relay is closed and there is no contract, keep it closed
                if self.contract_hb is None:
                    return False
                # If the relay is closed and in the last 5 minutes of >= 30 minute contract,
                #  keep it closed
                elif self.contract_hb.Contract.DurationMinutes >= 30:  
                    c = self.contract_hb.Contract
                    # TODO: go to the end of the hour if the contract is the max power
                    max_kw_with_turn_on = (1-self.ops.HpTurnOnMinutes/60) * self.ops.HpMaxKwEl
                    if self.contract_hb.Contract.AvgPowerWatts >= (max_kw_with_turn_on-1)*1000:
                        return False
                    else:
                        last_5 = c.StartS + (c.DurationMinutes - 5)*60  
                        if time.time() > last_5:
                            return False
        return True
        
    def is_storage_full(self) -> bool:
        if self.storage_declared_full and time.time() - self.storage_full_since < 15*60:
            self.log(f"Storage was declared full {round((time.time() - self.storage_full_since)/60)} minutes ago")
            return True
        else:
            tanks = self.layout.store_tanks
            last = tanks[max(tanks)] if tanks else None
            if HCN.store_cold_pipe in self.data.latest_temperatures_f:
                store_channel = HCN.store_cold_pipe
            elif last and last.depth3 in self.data.latest_temperatures_f:
                store_channel = last.depth3
            elif last and last.depth2 in self.data.latest_temperatures_f:
                store_channel = last.depth2
            elif last and last.depth1 in self.data.latest_temperatures_f:
                store_channel = last.depth1
            else:
                self.send_warning(summary="storage_full_fail", details="Impossible to know if the storage is full, store-cold-pipe not found!")
                return True
            store_channel_temp = self.data.latest_temperatures_f[store_channel]
            if store_channel_temp > self.ops.HeatingCurve.MaxEwtF: 
                self.log(f"Storage is full ({store_channel_temp} > {self.ops.HeatingCurve.MaxEwtF} F).")
                self.storage_declared_full = True
                self.storage_full_since = time.time()
                return True
            else:
                self.log(f"Storage is not full (store-cold-pipe <= {self.ops.HeatingCurve.MaxEwtF} F).")
                self.storage_declared_full = False
                return False
