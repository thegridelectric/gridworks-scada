import time
from typing import Optional

from actors.local_control.house0.tou_base import LocalControlTouBase
from gwsproto.enums import (
    LocalControlAllTanksEvent, LocalControlAllTanksState, LocalControlTopState,
    SeasonalStorageMode
)
from gwsproto.named_types import SingleMachineState
from gwsproto.names.hydronic_spaceheat.channel_names import HydronicSpaceheatChannelNames as HCN
from transitions import Machine

from scada_app_interface import ScadaAppInterface


class AllTanksStoreOnlyLocalControl(LocalControlTouBase):
    """House0 AllTanks heating from the store alone; the heat pump is not used.

    The store discharges into the buffer while the buffer is empty and the
    store is useful (its first tank's top more than STORE_MARGIN_F over the
    buffer top), and stops when the buffer is full or the store is spent
    (its top no warmer than the buffer top). With the buffer empty and no
    useful store, the house goes to the oil boiler: the base's InBackup
    top state, entered here on the plant condition instead of the cold
    watch, and left when the store is useful again (recharged by hand in
    Admin). The heat pump is turned off at actuator init and never turned
    on. Only the HpOff states of the AllTanks machine are reachable; the
    OnPeak/OffPeak names of the events say nothing here.
    """
    STORE_MARGIN_F = 5.4
    """The store's top over the buffer top at which a discharge starts."""

    states = LocalControlAllTanksState.values()

    transitions = [
            {"trigger": "OnPeakBufferEmpty", "source": "Initializing", "dest": "HpOffStoreDischarge"},
            {"trigger": "OffPeakBufferFullStorageReady", "source": "Initializing", "dest": "HpOffStoreOff"},
            {"trigger": "OnPeakBufferEmpty", "source": "HpOffStoreOff", "dest": "HpOffStoreDischarge"},
            {"trigger": "OnPeakBufferFull", "source": "HpOffStoreDischarge", "dest": "HpOffStoreOff"},
            {"trigger": "OnPeakStorageColderThanBuffer", "source": "HpOffStoreDischarge", "dest": "HpOffStoreOff"},
        ] + [
                {"trigger": "GoDormant", "source": state, "dest": "Dormant"}
                for state in states if state != "Dormant"
        ] + [{"trigger": "WakeUp", "source": "Dormant", "dest": "Initializing"}]

    def __init__(self, name: str, services: ScadaAppInterface):
        super().__init__(name, services)
        if self.ops.FamilyParams.SeasonalStorageMode != SeasonalStorageMode.AllTanks:
            raise Exception(f"Expect AllTanks LocalControl, got {self.ops.FamilyParams.SeasonalStorageMode}")
        tanks = self.layout.store_tanks
        if not tanks:
            raise Exception("AllTanksStoreOnly needs a store tank to read the store's top from")
        self.store_top_channel: str = tanks[min(tanks)].depth1
        """The first store tank's top: the hot end on discharge."""

        self.machine = Machine(
            model=self,
            states=AllTanksStoreOnlyLocalControl.states,
            transitions=AllTanksStoreOnlyLocalControl.transitions,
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

    def initialize_actuators(self):
        """The base's init, then the heat pump off, whatever the peak."""
        super().initialize_actuators()
        if self.actuators_initialized:
            self.log("Store only: turning off HP")
            self.turn_off_hp(from_node=self.normal_node)

    def leaves_cold_state(self) -> bool:
        """InBackup returns to Normal when the house is not cold and the
        store is useful again; the peak says nothing. Without the store
        or buffer reading the boiler holds."""
        return not self.house_cold and self.store_useful()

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
            if self.state == LocalControlAllTanksState.Initializing:
                if self.is_buffer_empty() and self.store_useful():
                    self.trigger_normal_event(LocalControlAllTanksEvent.OnPeakBufferEmpty)
                elif self.is_buffer_empty() and self.readings_present():
                    self.go_to_boiler()
                    return
                else:
                    self.trigger_normal_event(LocalControlAllTanksEvent.OffPeakBufferFullStorageReady)

            elif self.state == LocalControlAllTanksState.HpOffStoreOff:
                if self.is_buffer_empty():
                    if self.store_useful():
                        self.trigger_normal_event(LocalControlAllTanksEvent.OnPeakBufferEmpty)
                    elif self.readings_present():
                        self.go_to_boiler()
                        return

            elif self.state == LocalControlAllTanksState.HpOffStoreDischarge:
                if self.is_buffer_full():
                    self.trigger_normal_event(LocalControlAllTanksEvent.OnPeakBufferFull)
                elif self.store_spent():
                    if self.is_buffer_empty():
                        self.go_to_boiler()
                        return
                    self.trigger_normal_event(LocalControlAllTanksEvent.OnPeakStorageColderThanBuffer)

        if (self.state != previous_state) and self.top_state == LocalControlTopState.Normal:
            self.update_relays(previous_state)

    def go_to_boiler(self) -> None:
        """Buffer empty and no useful store: the base's InBackup, by the
        plant condition. The normal machine goes Dormant on the way."""
        self.log("Buffer empty and store spent: going to the boiler (InBackup)")
        self.trigger_system_cold_event()

    def update_relays(self, previous_state) -> None:
        if self.top_state != LocalControlTopState.Normal:
            raise Exception("Can not go into update_relays if top state is not Normal")
        if self.state == LocalControlAllTanksState.Dormant or self.state == LocalControlAllTanksState.Initializing:
            return
        if "StoreDischarge" in self.state:
            self.turn_on_store_pump(command_node=self.normal_node)
        else:
            self.turn_off_store_pump(command_node=self.normal_node)
        self.valved_to_discharge_store(from_node=self.normal_node)

    def buffer_top_f(self) -> Optional[float]:
        temps = self.data.latest_temperatures_f
        for ch in (HCN.buffer.depth1, HCN.buffer.depth2, HCN.buffer.depth3):
            if ch in temps:
                return temps[ch]
        return None

    def store_top_f(self) -> Optional[float]:
        return self.data.latest_temperatures_f.get(self.store_top_channel)

    def readings_present(self) -> bool:
        return self.buffer_top_f() is not None and self.store_top_f() is not None

    def store_useful(self) -> bool:
        """The store's top is more than STORE_MARGIN_F over the buffer top.
        False without either reading."""
        buffer_top, store_top = self.buffer_top_f(), self.store_top_f()
        if buffer_top is None or store_top is None:
            return False
        return store_top > buffer_top + self.STORE_MARGIN_F

    def store_spent(self) -> bool:
        """The store's top is no warmer than the buffer top. False without
        either reading."""
        buffer_top, store_top = self.buffer_top_f(), self.store_top_f()
        if buffer_top is None or store_top is None:
            return False
        return store_top <= buffer_top
