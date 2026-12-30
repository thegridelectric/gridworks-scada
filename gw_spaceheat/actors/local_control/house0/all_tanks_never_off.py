import time


from actors.local_control.house0.tou_base import LocalControlTouBase
from gwsproto.enums import (
    LocalControlAllTanksEvent, LocalControlAllTanksState, LocalControlTopState,
    SeasonalStorageMode
)

from gwsproto.named_types import SingleMachineState
from gwsproto.names.hydronic_spaceheat.node_names import HydronicSpaceheatNodeNames as HSNN
from transitions import Machine

from scada_app_interface import ScadaAppInterface


class AllTanksNeverOffLocalControl(LocalControlTouBase):
    """House0 AllTanks heating with the heat pump kept running.

    The heat pump heats the buffer while the buffer is empty and the store
    while the buffer is full, with no regard to the TOU schedule. It turns
    off only when the store is hot: the top of the last store tank reaches
    STORE_HOT_F, or the water returning to the heat pump reaches MAX_EWT_F.
    Off, it discharges the store into the buffer when the buffer is empty,
    and turns the heat pump back on when the buffer is empty and the store
    is no warmer than the buffer. The states and events are those of the
    AllTanks machine; their OnPeak/OffPeak names say nothing here.
    """
    DEFROST_TIMEOUT_MINUTES = 20
    STORE_DEFROST_DETECTION_MINUTES = 10
    TURNS_HP_OFF_AT_ONPEAK_INIT = False
    STORE_HOT_F = 170
    """The top of the last store tank at which the store is hot."""
    MAX_EWT_F = 155
    """Water returning to the heat pump at which the store is hot, whatever
    the tank tops read."""

    states = LocalControlAllTanksState.values()

    transitions = [
            # Initializing
            {"trigger": "OffPeakBufferEmpty", "source": "Initializing", "dest": "HpOnStoreOff"},
            {"trigger": "OffPeakBufferFullStorageNotReady", "source": "Initializing", "dest": "HpOnStoreOff"},
            {"trigger": "OffPeakBufferFullStorageReady", "source": "Initializing", "dest": "HpOffStoreOff"},
            # Starting at: HP on, Store off ============= HP -> buffer
            {"trigger": "OffPeakBufferFullStorageNotReady", "source": "HpOnStoreOff", "dest": "HpOnStoreCharge"},
            {"trigger": "OffPeakBufferFullStorageReady", "source": "HpOnStoreOff", "dest": "HpOffStoreOff"},
            # Starting at: HP on, Store charging ======== HP -> storage
            {"trigger": "OffPeakBufferEmpty", "source": "HpOnStoreCharge", "dest": "HpOnStoreOff"},
            {"trigger": "OffPeakStorageReady", "source": "HpOnStoreCharge", "dest": "HpOffStoreOff"},
            {"trigger": "DefrostDetected", "source": "HpOnStoreCharge", "dest": "HpOnStoreOff"},
            # Starting at: HP off, Store off ============ store is hot
            {"trigger": "OnPeakBufferEmpty", "source": "HpOffStoreOff", "dest": "HpOffStoreDischarge"},
            {"trigger": "OffPeakBufferEmpty", "source": "HpOffStoreOff", "dest": "HpOnStoreOff"},
            # Starting at: Hp off, Store discharging ==== Storage -> buffer
            {"trigger": "OnPeakBufferFull", "source": "HpOffStoreDischarge", "dest": "HpOffStoreOff"},
            {"trigger": "OnPeakStorageColderThanBuffer", "source": "HpOffStoreDischarge", "dest": "HpOffStoreOff"},
        ] + [
                {"trigger": "GoDormant", "source": state, "dest": "Dormant"}
                for state in states if state != "Dormant"
        ] + [{"trigger":"WakeUp", "source": "Dormant", "dest": "Initializing"}]


    def __init__(self, name: str, services: ScadaAppInterface):
        super().__init__(name, services)
        if self.ops.FamilyParams.SeasonalStorageMode != SeasonalStorageMode.AllTanks:
            raise Exception(f"Expect AllTanks LocalControl, got {self.ops.FamilyParams.SeasonalStorageMode}")

        tanks = self.layout.store_tanks
        if not tanks:
            raise Exception("AllTanksNeverOff needs a store tank to read the store's last top from")
        self.last_tank_top_channel: str = tanks[max(tanks)].depth1
        self.time_hp_turned_on = None
        self.defrost_detected_since = None
        self.time_started_charging_store = None

        self.machine = Machine(
            model=self,
            states=AllTanksNeverOffLocalControl.states,
            transitions=AllTanksNeverOffLocalControl.transitions,
            initial=LocalControlAllTanksState.Initializing,
            send_event=True,
        )
        self.state: LocalControlAllTanksState = LocalControlAllTanksState.Initializing

    def trigger_normal_event(self, event: LocalControlAllTanksEvent) -> None:
        now_ms = int(time.time() * 1000)
        orig_state = self.state
        # The model has two machines; the top machine owns `trigger`, so
        # the normal machine's events go by their own trigger methods.
        getattr(self, event.value)()
        self.log(f"{event}: {orig_state} -> {self.state}")
        self._send_to(
            self.primary_scada,
            SingleMachineState(
                MachineHandle=self.normal_node.handle,
                StateEnum=LocalControlAllTanksState.enum_name(),
                State=self.state,
                UnixMs=now_ms,
                Cause=event
            )
        )

    def normal_node_state(self) -> str:
        return self.state

    def is_initializing(self) -> bool:
        return self.state == LocalControlAllTanksState.Initializing

    def normal_node_goes_dormant(self) -> None:
        """GoDormant: Any -> Dormant for self.state"""
        if self.state != LocalControlAllTanksState.Dormant:
            self.trigger_normal_event(LocalControlAllTanksEvent.GoDormant)

    def normal_node_wakes_up(self) -> None:
        """WakeUp: Dormant -> Initializing for self.state"""
        if self.state == LocalControlAllTanksState.Dormant:
            self.trigger_normal_event(LocalControlAllTanksEvent.WakeUp)
            self.time_since_blind = None
            self.engage_brain()

    def engage_brain(self) -> None:
        """
        Manages the logic for the Normal top state, (ie. self.state)
        """
        if self.top_state != LocalControlTopState.Normal:
            self.log(f"brain is only for Normal top state, not {self.top_state}")
            return

        if self.state == LocalControlAllTanksState.Dormant:
            self.alert("Bad LocalControl State", "TopState Normal, state Dormant!")
            self.trigger_normal_event(LocalControlAllTanksEvent.WakeUp)

        if not self.actuators_initialized:
            self.initialize_actuators()

        previous_state = self.state

        if self.just_before_onpeak() or self.setpoints_at_onpeak_start=={}:
            self.refresh_setpoints_at_onpeak_start()

        if not (self.heating_forecast and self.buffer_fresh()):
            if self.time_since_blind is None:
                self.time_since_blind = time.time()
            elif time.time() - self.time_since_blind > self.BLIND_MINUTES*60:
                self.log("Scada is missing forecasts and/or critical temperatures since at least 5 min.")
                self.log("Moving into ScadaBlind top state")
                self.trigger_missing_data()
            elif self.time_since_blind is not None:
                self.log(f"Blind since {int(time.time() - self.time_since_blind)} seconds")
        else:
            if self.time_since_blind is not None:
                self.time_since_blind = None
            if self.state==LocalControlAllTanksState.Initializing:
                if self.is_buffer_empty():
                    self.trigger_normal_event(LocalControlAllTanksEvent.OffPeakBufferEmpty)
                elif self.is_store_hot():
                    self.trigger_normal_event(LocalControlAllTanksEvent.OffPeakBufferFullStorageReady)
                else:
                    self.trigger_normal_event(LocalControlAllTanksEvent.OffPeakBufferFullStorageNotReady)

            elif self.state==LocalControlAllTanksState.HpOnStoreOff:
                if self.is_buffer_full():
                    if self.is_store_hot():
                        self.trigger_normal_event(LocalControlAllTanksEvent.OffPeakBufferFullStorageReady)
                    elif self.time_hp_turned_on is None:
                        self.log("Could not find HP turn on time")
                        self.alert("Could not find HP turn on time", "")
                        self.trigger_normal_event(LocalControlAllTanksEvent.OffPeakBufferFullStorageNotReady)
                    elif time.time() - self.time_hp_turned_on < self.ops.HpTurnOnMinutes*60:
                        self.log(f"HP warmup: {round((time.time() - self.time_hp_turned_on)/60, 1)} min since HP turned on, waiting {self.ops.HpTurnOnMinutes} min before charging store")
                    elif self.hp_in_defrost():
                        if self.defrost_detected_since is None:
                            self.defrost_detected_since = int(time.time())
                        if time.time() - self.defrost_detected_since < self.DEFROST_TIMEOUT_MINUTES*60:
                            self.log("In defrost, waiting before charging store")
                        else:
                            self.log("Defrost timeout reached, charging store")
                            self.defrost_detected_since = None
                            self.trigger_normal_event(LocalControlAllTanksEvent.OffPeakBufferFullStorageNotReady)
                    else:
                        self.defrost_detected_since = None
                        self.trigger_normal_event(LocalControlAllTanksEvent.OffPeakBufferFullStorageNotReady)

            elif self.state==LocalControlAllTanksState.HpOnStoreCharge:
                if self.hp_in_defrost():
                    if self.time_started_charging_store is not None and \
                            time.time() - self.time_started_charging_store > self.STORE_DEFROST_DETECTION_MINUTES*60:
                        self.defrost_detected_since = time.time()
                        self.trigger_normal_event(LocalControlAllTanksEvent.DefrostDetected)
                    else:
                        self.log(f"Just started charging store (first {self.STORE_DEFROST_DETECTION_MINUTES} minutes), not yet detecting defrosts")
                elif self.is_buffer_empty():
                    self.trigger_normal_event(LocalControlAllTanksEvent.OffPeakBufferEmpty)
                elif self.is_store_hot():
                    self.trigger_normal_event(LocalControlAllTanksEvent.OffPeakStorageReady)

            elif self.state==LocalControlAllTanksState.HpOffStoreOff:
                if self.is_buffer_empty():
                    if self.is_storage_colder_than_buffer():
                        self.trigger_normal_event(LocalControlAllTanksEvent.OffPeakBufferEmpty)
                    else:
                        self.trigger_normal_event(LocalControlAllTanksEvent.OnPeakBufferEmpty)

            elif self.state==LocalControlAllTanksState.HpOffStoreDischarge:
                if self.is_buffer_full():
                    self.trigger_normal_event(LocalControlAllTanksEvent.OnPeakBufferFull)
                elif self.is_storage_colder_than_buffer():
                    self.trigger_normal_event(LocalControlAllTanksEvent.OnPeakStorageColderThanBuffer)

        if (self.state != previous_state) and self.top_state == LocalControlTopState.Normal:
            self.update_relays(previous_state)

    def update_relays(self, previous_state) -> None:
        if self.top_state != LocalControlTopState.Normal:
            raise Exception("Can not go into update_relays if top state is not Normal")
        if self.state == LocalControlAllTanksState.Dormant or self.state == LocalControlAllTanksState.Initializing:
            return
        if "HpOn" not in previous_state and "HpOn" in self.state:
            self.turn_on_hp(from_node=self.normal_node)
            self.time_hp_turned_on = time.time()
        if "HpOff" not in previous_state and "HpOff" in self.state:
            self.turn_off_hp(from_node=self.normal_node)
            self.time_hp_turned_on = None
        if "StoreDischarge" in self.state:
            self.turn_on_store_pump(command_node=self.normal_node)
        else:
            self.turn_off_store_pump(command_node=self.normal_node)
        if "StoreCharge" in self.state:
            self.valved_to_charge_store(from_node=self.normal_node)
        else:
            self.valved_to_discharge_store(from_node=self.normal_node)
        if "HpOnStoreOff" in previous_state and "HpOnStoreCharge" in self.state:
            self.log("Store was off and is now charging")
            self.time_started_charging_store = time.time()
        else:
            self.time_started_charging_store = None

    def is_store_hot(self) -> bool:
        """The store is hot when the top of its last tank reads STORE_HOT_F
        or more, or the water returning to the heat pump (store cold pipe,
        else hp-ewt) reads MAX_EWT_F or more. Without either reading, the
        store is not hot."""
        temps = self.data.latest_temperatures_f
        if self.last_tank_top_channel in temps:
            top_f = temps[self.last_tank_top_channel]
            if top_f >= self.STORE_HOT_F:
                self.log(f"Store hot: {self.last_tank_top_channel} {top_f} F >= {self.STORE_HOT_F} F")
                return True
        if HSNN.store_cold_pipe in temps:
            ewt_channel = HSNN.store_cold_pipe
        elif HSNN.hp_ewt in temps:
            ewt_channel = HSNN.hp_ewt
        else:
            return False
        ewt_f = temps[ewt_channel]
        if ewt_f >= self.MAX_EWT_F:
            self.log(f"Store hot: {ewt_channel} {ewt_f} F >= {self.MAX_EWT_F} F, the heat pump can take no more")
            return True
        return False
