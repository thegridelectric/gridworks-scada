import asyncio
from abc import abstractmethod
from datetime import datetime, timedelta
from typing import List, Optional, Sequence
import time
from gwproactor import MonitoredName
from gwproactor.message import PatInternalWatchdogMessage
from gwproto import Message

from gwsproto.data_classes.sh_node import ShNode
from gwsproto.named_types import SyncedReadings
from result import Ok, Result
from transitions import Machine
from gwsproto.names.hydronic_spaceheat.channel_names import (
    HydronicSpaceheatChannelNames as HCN,
)
from gwsproto.names.hydronic_spaceheat.node_names import (
    HydronicSpaceheatNodeNames as HSNN,
)

from gwsproto.enums import (
    ActorClass, LocalControlTopEvent,
    LocalControlTopState,
)
from gwsproto.named_types import (ActuatorsReady,
            GoDormant, HeatingForecast,
            SingleMachineState, SingleReading, WakeUp)
from gwsproto.names.house0.node_names import House0NodeNames

from actors.procedural.boiler_backup_monitor import BoilerBackupMonitor
from actors.procedural.dist_pump_doctor import DistPumpDoctor
from actors.procedural.dist_pump_monitor import DistPumpMonitor
from actors.procedural.heat_pump_monitor import HeatPumpMonitor
from actors.procedural.store_pump_doctor import StorePumpDoctor
from actors.procedural.store_pump_monitor import StorePumpMonitor

from actors.hydronic.house0 import House0Hydronic
from actors.in_process_messages import ChannelSubscribe, HeatPumpDown, HouseCold, HouseWarm
from actors.scada_data import (
    HeatPumpFailure,
    clear_heat_pump_failure,
    load_heat_pump_failure,
    save_heat_pump_failure,
)
from scada_app_interface import ScadaAppInterface


# Glitch summaries
BOILER_BACKUP_FAILED = "boiler-backup-failed"
HEAT_PUMP_NOT_RUNNING = "heat-pump-not-running"
NO_WORKING_HEAT_SOURCE = "no-working-heat-source"


class LocalControlTouBase(House0Hydronic):
    """Manages the top level state machine for home alone in a time of use framework. Every home 
    alone node has a strategy. That strategy is in charge of how the "normal" home alone code works. Strategy-specific code
    should inherit from this base class."""
    MAIN_LOOP_SLEEP_SECONDS = 60
    BLIND_MINUTES = 5
    HEAT_PUMP_RETRY_MARGIN_MINUTES = 5


    COLD_STATES = (LocalControlTopState.InBackup, LocalControlTopState.ColdOverride)
    top_states = [
        LocalControlTopState.Dormant,
        LocalControlTopState.InBackup,
        LocalControlTopState.ColdOverride,
        LocalControlTopState.Normal,
        LocalControlTopState.ScadaBlind,
    ]
    top_transitions = [
        {"trigger": "TopGoDormant", "source": "Normal", "dest": "Dormant"},
        {"trigger": "TopGoDormant", "source": "InBackup", "dest": "Dormant"},
        {"trigger": "TopGoDormant", "source": "ColdOverride", "dest": "Dormant"},
        {"trigger": "TopGoDormant", "source": "ScadaBlind", "dest": "Dormant"},
        {"trigger": "TopWakeUp", "source": "Dormant", "dest": "Normal"},
        {"trigger": "SystemCold", "source": ["Normal", "ScadaBlind"], "dest": "InBackup"},
        {"trigger": "SystemColdNoBackup", "source": ["Normal", "ScadaBlind"], "dest": "ColdOverride"},
        {"trigger": "CriticalZonesAtSetpointOffpeak", "source": "InBackup", "dest": "Normal"},
        {"trigger": "BackupFailed", "source": "InBackup", "dest": "ColdOverride"},
        {"trigger": "CriticalZonesAtSetpointOffpeak", "source": "ColdOverride", "dest": "Normal"},
        {"trigger": "MissingData", "source": "Normal", "dest": "ScadaBlind"},
        {"trigger": "DataAvailable", "source": "ScadaBlind", "dest": "Normal"},
    ]

    def __init__(self, name: str, services: ScadaAppInterface):
        super().__init__(name, services)

        self._stop_requested: bool = False
        self.hardware_layout = self._services.hardware_layout
        
        self.time_since_blind: Optional[float] = None
        self.house_cold = False
        self.scadablind_scada = False
        self.scadablind_boiler = False

        self.top_machine = Machine(
            model=self,
            states=LocalControlTouBase.top_states,
            transitions=LocalControlTouBase.top_transitions,
            initial=LocalControlTopState.Normal,
            send_event=False,
            model_attribute="top_state",
        )  
        self.top_state = LocalControlTopState.Normal
        self.set_command_tree(boss_node=self.normal_node)
        self.actuators_initialized = False
        self.actuators_ready = False
        self.dist_pump_doctor = DistPumpDoctor(host=self)
        self.dist_pump_monitor = DistPumpMonitor(host=self,doctor=self.dist_pump_doctor)
        self.store_pump_doctor = StorePumpDoctor(host=self)
        self.store_pump_monitor = StorePumpMonitor(host=self,doctor=self.store_pump_doctor)
        self.boiler_backup_monitor = BoilerBackupMonitor(host=self)
        self.heat_pump_monitor = HeatPumpMonitor(host=self)
        self.no_heat_source_reported = False
        self.dist_pump_recovery_enabled = self._dist_pump_recovery_enabled()
        self.store_pump_recovery_enabled = self._store_pump_recovery_enabled()
        if not self.dist_pump_recovery_enabled:
            self.log("Dist pump recovery disabled: required relay/010V nodes are not present in layout")
        if not self.store_pump_recovery_enabled:
            self.log("Store pump recovery disabled: required relay/010V nodes are not present in layout")
        if self.boiler_backup_monitor.enabled:
            self.log(f"Boiler backup monitor enabled: {self.boiler_backup_monitor.parameters()}")
        else:
            self.log(f"Boiler backup monitor disabled: {HCN.oil_boiler_pwr} is not in the layout")
        if self.heat_pump_monitor.enabled:
            self.log(f"Heat pump monitor enabled: {self.heat_pump_monitor.parameters()}")
            self.restore_heat_pump_outage()
        else:
            self.log("Heat pump monitor disabled: the layout lacks hp-odu power or the hp failsafe relay channel")


    @property
    def normal_node(self) -> ShNode:
        return self.layout.local_control_normal_node

    @property
    def backup_node(self) -> ShNode:
        """
        The node / state machine responsible
        for backup operations
        """
        return self.layout.local_control_backup_node

    @property
    def cold_override_node(self) -> ShNode:
        """
        The node / state machine that runs the heat pump through the
        peak because the house is cold
        """
        return self.layout.local_control_cold_override_node

    def uses_backup_when_cold(self) -> bool:
        """The ops word says so, and the backup has not failed lately"""
        return self.ops.UsesBackupWhenCold and not self.backup_failed()

    def backup_failed(self) -> bool:
        """The backup failed lately and is not to be used"""
        return self.boiler_backup_monitor.backup_failed(time.monotonic())

    def heat_pump_unavailable(self) -> bool:
        """The heat pump failed lately and is not to be called"""
        return self.heat_pump_monitor.unavailable(time.monotonic())

    def is_onpeak(self) -> bool:
        """In an on-peak window, or the heat pump is unavailable: local
        control then runs as it does on-peak, the heat pump off and the
        store discharging into the buffer, until the heat pump may be tried
        again."""
        return super().is_onpeak() or self.heat_pump_unavailable()

    def may_leave_cold_state(self) -> bool:
        """Off-peak. In backup with the heat pump down, leaving is a retry
        that turns the boiler off, so it also takes room for a whole one
        before the next on-peak window: HEAT_PUMP_NOT_RUNNING_MINUTES, plus
        HEAT_PUMP_RETRY_MARGIN_MINUTES for the call to start and for
        is_onpeak being true shortly before the window."""
        if self.is_onpeak():
            return False
        if self.top_state != LocalControlTopState.InBackup or not self.heat_pump_monitor.down:
            return True
        retry_minutes = (
            self.heat_pump_monitor.HEAT_PUMP_NOT_RUNNING_MINUTES + self.HEAT_PUMP_RETRY_MARGIN_MINUTES
        )
        if self.in_onpeak_window(datetime.now(self.timezone) + timedelta(minutes=retry_minutes)):
            self.heat_pump_monitor.log(
                f"on-peak starts within {retry_minutes} min, too soon for a retry: staying in backup"
            )
            return False
        return True

    def needs_backup_for_dead_heat_pump(self) -> bool:
        """In Normal, the heat pump is down and not to be called now, the
        stores are empty and the backup may be used: nothing heats the house
        until the backup does. False until the actuators are initialized and
        the usable energy is known, which reads as 0 before that. Asked after
        engage_brain, which turns the heat pump off first."""
        return (
            self.top_state == LocalControlTopState.Normal
            and self.heat_pump_monitor.down
            and self.actuators_initialized
            and not self.is_initializing()
            and self.data.channel_has_value(HCN.usable_energy)
            and self.uses_backup_when_cold()
            and self.is_onpeak()
            and self.stores_empty()
        )

    @property
    def scada_blind_node(self) -> ShNode:
        """
        THe node / state machine responsible
        for when the scada has missing data (forecasts / temperatures)
        """
        return self.layout.local_control_scada_blind_node

    @property
    def heating_forecast(self) -> HeatingForecast | None:
        """Local control's heating forecast: the load raised by the ops
        word's LoadOverestimationPercent. The leaf ally and the cold watch
        read the house as forecast instead."""
        return self.data.local_control_heating_forecast

    def trigger_top_event(self, cause: LocalControlTopEvent) -> None:
        """
        Trigger top event. Set relays_initialized to False if top state
        is Dormant. Report state change.
        """
        orig_state = self.top_state
        now_ms = int(time.time() * 1000)
        if cause == LocalControlTopEvent.SystemCold:
            self.SystemCold()
        elif cause == LocalControlTopEvent.SystemColdNoBackup:
            self.SystemColdNoBackup()
        elif cause == LocalControlTopEvent.TopGoDormant:
            self.TopGoDormant()
        elif cause == LocalControlTopEvent.TopWakeUp:
            self.TopWakeUp()
        elif cause == LocalControlTopEvent.MissingData:
            self.MissingData()
        elif cause == LocalControlTopEvent.DataAvailable:
            self.DataAvailable()
        elif cause == LocalControlTopEvent.CriticalZonesAtSetpointOffpeak:
            self.CriticalZonesAtSetpointOffpeak()
        elif cause == LocalControlTopEvent.BackupFailed:
            self.BackupFailed()
        else:
            raise Exception(f"Unknown top event {cause}")
        
        self.log(f"Top State {cause.value}: {orig_state} -> {self.top_state}")
        if self.top_state == LocalControlTopState.Normal:
            self.actuators_initialized = False
            self.log("need to initialize actuators again")

        self._send_to(
            self.primary_scada,
            SingleMachineState(
                MachineHandle=self.node.handle,
                StateEnum=LocalControlTopState.enum_name(),
                State=self.top_state,
                UnixMs=now_ms,
                Cause=cause.value,
            ),
        )
        self.log("Set top state command tree")

    @property
    def monitored_names(self) -> Sequence[MonitoredName]:
        return [MonitoredName(self.name, self.MAIN_LOOP_SLEEP_SECONDS * 2.1)]

    def _has_layout_nodes(self, names: list[str]) -> bool:
        return all(self.layout.node(name) is not None for name in names)

    def _dist_pump_recovery_enabled(self) -> bool:
        # The circuits' relays are required actuators (gw.house0.layout
        # RequiredActuators), so the 0-10V output is the one that can be absent.
        return self._has_layout_nodes([HSNN.dist_010v])

    def _store_pump_recovery_enabled(self) -> bool:
        return self._has_layout_nodes(
            [
                HSNN.store_010v,
                House0NodeNames.store_charge_discharge_relay,
                HSNN.store_pump_relay,
            ]
        )

    async def main(self):
        await asyncio.sleep(5)
        while not self._stop_requested:
            self._send(PatInternalWatchdogMessage(src=self.name))

            # Watched whoever holds the tree: a leaf ally calls the heat pump too
            self.check_heat_pump(time.monotonic())

            self.log(f"Top state: {self.top_state}")
            self.log(f"LocalControl: {self.ops.FamilyParams.SeasonalStorageMode}  |  State: {self.normal_node_state()}")

            if self.top_state == LocalControlTopState.Dormant:
                await asyncio.sleep(self.MAIN_LOOP_SLEEP_SECONDS)
                continue

            # update zone setpoints if just before a new onpeak
            if  self.just_before_onpeak() or self.setpoints_at_onpeak_start=={}:
                self.refresh_setpoints_at_onpeak_start()

            # Verify distribution pump health; initiate recovery if needed
            if self.dist_pump_recovery_enabled and self.dist_pump_monitor.needs_recovery():
                await self.dist_pump_doctor.run()

            # Verify store pump health; initiate recovery if needed
            if self.store_pump_recovery_enabled and self.store_pump_monitor.needs_recovery():
                await self.store_pump_doctor.run()

            # Hand the house back to the heat pump if the boiler is not firing
            if self.top_state == LocalControlTopState.InBackup:
                self.check_boiler_backup(time.monotonic())

            # Update top state
            if self.top_state in self.COLD_STATES and not self.house_cold and self.may_leave_cold_state():
                self.trigger_zones_at_setpoint_offpeak()
            elif self.top_state == LocalControlTopState.ScadaBlind:
                if self.heating_forecast and self.buffer_fresh():
                    self.log("Forecasts and temperatures are both available again!")
                    self.trigger_data_available()
                elif self.is_onpeak() and self.uses_backup_when_cold():
                    if not self.scadablind_boiler:
                        self.aquastat_ctrl_switch_to_boiler(from_node=self.scada_blind_node)
                        self.scadablind_boiler = True
                        self.scadablind_scada = False
                        self.log("ScadaBlind: switching to boiler onpeak")
                else:
                    if not self.scadablind_scada:
                        self.aquastat_ctrl_switch_to_scada(from_node=self.scada_blind_node)
                        self.scadablind_boiler = False
                        self.scadablind_scada = True
                        self.log("ScadaBlind: switching to Aqaustatically controlled SCADA offpeak")

            if self.top_state == LocalControlTopState.Normal:
                self.engage_brain()

            if self.needs_backup_for_dead_heat_pump():
                self.heat_pump_monitor.log("the heat pump is down and the stores are empty: going to backup")
                self.trigger_system_cold_event()
            await asyncio.sleep(self.MAIN_LOOP_SLEEP_SECONDS)

    @property
    def command_node(self) -> ShNode:
        """
        top of command tree

        This is used by procedural, non-transactive interrupts.
        Always returns an ShNode, even if authority is degraded.
        """
        if self.top_state == LocalControlTopState.ScadaBlind:
            return self.scada_blind_node

        if self.top_state == LocalControlTopState.InBackup:
            return self.backup_node

        if self.top_state == LocalControlTopState.ColdOverride:
            return self.cold_override_node

        return self.normal_node

    @abstractmethod
    def normal_node_state(self) -> str:
        """ Return the state of the 'normal' state machine"""
        raise NotImplementedError

    @abstractmethod
    def is_initializing(self) -> bool:
        raise NotImplementedError

    @abstractmethod
    def normal_node_goes_dormant(self) -> None:
        """Trigger GoDormant event"""
        raise NotImplementedError

    @abstractmethod
    def normal_node_wakes_up(self) -> None:
        raise NotImplementedError

    @abstractmethod
    def engage_brain(self) -> None:
        """
        Manages the logic for the Normal top state, (ie. self.state)
        """
        raise NotImplementedError

    @abstractmethod
    def update_relays(self, previous_state) -> None:
        raise NotImplementedError

    def initialize_actuators(self):
        if not self.actuators_ready:
            self.log("Waiting to initialize actuators until actuator drivers are ready!")
            return
        self.log("Initializing relays")
        if self.top_state != LocalControlTopState.Normal:
            raise Exception("Can not go into initialize relays if top state is not Normal")
        
        h_normal_relays =  {
            relay
            for relay in self.my_actuators()
            if relay.ActorClass == ActorClass.Relay and
            self.the_boss_of(relay) == self.normal_node
        }

        # The relays local control switches itself at init, and the relays
        # the layout fixes under another owner (hp-boss, the sieg loop where
        # the plant has one), are left alone.
        excluded_relays = {
            self.layout.hp_failsafe_relay,
            self.layout.aquastat_control_relay,
        } | {relay for _, relays in self.layout.fixed_subtrees for relay in relays}

        target_relays: List[ShNode] = list(h_normal_relays - excluded_relays)
    
        target_relays.sort(key=lambda x: x.Name)
        self.log("de-energizing most relays")
        for relay in target_relays:
            self.de_energize(relay, from_node=self.normal_node)
        self.log("energizing certain critical relays")
        self.hp_failsafe_switch_to_scada(from_node=self.normal_node)
        self.aquastat_ctrl_switch_to_scada(from_node=self.normal_node)

        if self.is_onpeak():
            self.log("Is on peak: turning off HP")
            self.turn_off_hp(from_node=self.normal_node)

        try:
            self.log("Setting 010 defaults inside initialize_actuators")
            self.set_010_defaults(command_node=self.command_node)
        except ValueError as e:
            self.log(f"Trouble with set_010_defaults: {e}")
        self.actuators_initialized = True

    def trigger_system_cold_event(self) -> None:
        """
        Called on the cold watch's HouseCold, or without waiting for a cold
        zone when needs_backup_for_dead_heat_pump, to change top state from
        Normal or ScadaBlind to InBackup or ColdOverride, by whether the
        house uses its backup when cold and that backup has not failed
        lately; the cold states need no data.
        What it does:
          - changes command tree (the cold state's node is the boss)
          - updates the normal state to Dormant if needed
          - takes the actuator actions of the cold state
          - triggers SystemCold or SystemColdNoBackup
          - reports top state change
        """
        uses_backup = self.uses_backup_when_cold()
        self.set_command_tree(boss_node=self.backup_node if uses_backup else self.cold_override_node)
        if not self.top_state == LocalControlTopState.Dormant:
            self.normal_node_goes_dormant()
        if uses_backup:
            self.boiler_backup_monitor.start_watch(time.monotonic())
            self.backup_actuator_actions()
            self.trigger_top_event(cause=LocalControlTopEvent.SystemCold)
        else:
            self.cold_override_actuator_actions()
            self.trigger_top_event(cause=LocalControlTopEvent.SystemColdNoBackup)

    def trigger_zones_at_setpoint_offpeak(self):
        """
        Called to change top state from InBackup or ColdOverride to Normal
        """
        if self.top_state not in self.COLD_STATES:
            raise Exception("Should only call trigger_zones_at_setpoint_offpeak in transition from a cold state to Normal!")
        self.trigger_top_event(cause=LocalControlTopEvent.CriticalZonesAtSetpointOffpeak)
        self.set_command_tree(boss_node=self.normal_node)
        self.normal_node_wakes_up()

    def check_boiler_backup(self, now_s: float) -> None:
        """
        Called on each pass in InBackup. The watch on the boiler starts over
        while the house is warm, when the boiler may rest.
        """
        if not self.house_cold:
            self.boiler_backup_monitor.rest(now_s)
        elif self.boiler_backup_monitor.has_failed(now_s):
            self.trigger_backup_failed()

    def trigger_backup_failed(self) -> None:
        """
        Called to change top state from InBackup to ColdOverride because the
        boiler is not firing: the heat pump heats the house, on-peak too.
        Until the backup may be tried again, a cold house goes to
        ColdOverride rather than InBackup.
          - changes command tree (cold-override is the boss)
          - turns the heat pump off, so that the turn-on that follows starts
            it from HpOff: hp-boss may still believe it on from before backup
          - takes the actuator actions of ColdOverride
          - triggers BackupFailed and reports the top state change
        """
        if self.top_state != LocalControlTopState.InBackup:
            raise Exception("Should only call trigger_backup_failed in transition from InBackup to ColdOverride!")
        self.alert(
            BOILER_BACKUP_FAILED,
            f"The boiler {self.boiler_backup_monitor.failure} while the house was cold. "
            "Check its oil, its burner and its power reading. The heat pump heats the house "
            "(ColdOverride); the boiler is not used for "
            f"{self.boiler_backup_monitor.OIL_BOILER_RETRY_AFTER_HOURS} hours or until a restart.",
        )
        self.set_command_tree(boss_node=self.cold_override_node)
        self.turn_off_hp(from_node=self.cold_override_node)
        self.cold_override_actuator_actions()
        self.trigger_top_event(cause=LocalControlTopEvent.BackupFailed)

    def restore_heat_pump_outage(self) -> None:
        """
        Called at a boot. A heat pump that was down before the restart is
        still down: it is not called until its retry is due, the scada
        refuses dispatch, and its glitch is not sent again.
        """
        saved = load_heat_pump_failure(self.settings)
        if saved is None:
            return
        age_s = max(0.0, time.time() - saved.failed_unix_s)
        self.heat_pump_monitor.restore(time.monotonic() - age_s, saved.failure)
        self.data.heat_pump_down = True
        self.heat_pump_monitor.log(
            f"down since before the restart: {age_s / 60:.0f} min ago the heat pump {saved.failure}"
        )

    def save_heat_pump_outage(self) -> None:
        """Save the outage under way, or clear the saved one when there is
        none. A disk error only logs: the control of the house goes on."""
        try:
            if self.heat_pump_monitor.down:
                save_heat_pump_failure(
                    self.settings, HeatPumpFailure(time.time(), self.heat_pump_monitor.failure)
                )
            else:
                clear_heat_pump_failure(self.settings)
        except OSError as e:
            self.heat_pump_monitor.log(f"could not save the heat pump's state, a restart will not know it: {e}")

    def check_heat_pump(self, now_s: float) -> None:
        """
        Called on each pass, in every top state. A heat pump that fails is
        not called until it may be tried again (see is_onpeak); the first
        failure of an outage sends a critical glitch and tells the scada,
        which ends a dispatch contract and refuses dispatch while the heat
        pump is down; a retry that fails only logs. While the heat pump is
        down and the backup is not used, no source of heat works: one
        critical glitch says so, again only after either works. Each failure
        is saved, and cleared once the heat pump runs, so that a restart
        does not end the outage.
        """
        was_down = self.heat_pump_monitor.down
        failed = self.heat_pump_monitor.has_failed(now_s)
        self.data.heat_pump_down = self.heat_pump_monitor.down
        if failed or (was_down and not self.heat_pump_monitor.down):
            self.save_heat_pump_outage()
        if failed:
            retry_hours = self.heat_pump_monitor.HEAT_PUMP_RETRY_AFTER_HOURS
            if was_down:
                self.heat_pump_monitor.log(
                    f"the heat pump {self.heat_pump_monitor.failure} again; next try in {retry_hours} hours"
                )
            else:
                self.alert(
                    HEAT_PUMP_NOT_RUNNING,
                    f"The heat pump {self.heat_pump_monitor.failure}. Check its power, its "
                    "error codes and its call wiring. The store heats the house, then the "
                    f"backup once the store is empty; the heat pump is tried again every "
                    f"{retry_hours} hours until it runs.",
                )
                self._send_to(
                    self.primary_scada,
                    HeatPumpDown(Cause=f"the heat pump {self.heat_pump_monitor.failure}"),
                )
        elif was_down and not self.heat_pump_monitor.down:
            self.heat_pump_monitor.log("local control runs on its usual schedule again; the scada takes dispatch again")
        no_heat_source = self.heat_pump_monitor.down and not self.uses_backup_when_cold()
        if no_heat_source and not self.no_heat_source_reported:
            if self.backup_failed():
                backup = "the boiler is not firing either"
            else:
                backup = "the house does not use its backup when cold (UsesBackupWhenCold is false)"
            self.alert(
                NO_WORKING_HEAT_SOURCE,
                f"The heat pump does not run and {backup}. Only the heat left in the "
                "store and buffer heats the house.",
            )
        elif self.no_heat_source_reported and not no_heat_source:
            self.heat_pump_monitor.log("a source of heat works again (the heat pump runs or the backup may be used)")
        self.no_heat_source_reported = no_heat_source

    def trigger_missing_data(self):
        if self.top_state != LocalControlTopState.Normal:
            raise Exception("Should only call trigger_missing_data in transition from Normal to ScadaBlind!")
        self.set_command_tree(boss_node=self.scada_blind_node)
        self.normal_node_goes_dormant()
        self.scada_blind_actuator_actions()
        self.trigger_top_event(cause=LocalControlTopEvent.MissingData)
        self.scadablind_boiler = False
        self.scadablind_scada = False

    def trigger_data_available(self):
        if self.top_state != LocalControlTopState.ScadaBlind:
            raise Exception("Should only call trigger_data_available in transition from ScadaBlind to Normal!")

        self.trigger_top_event(cause=LocalControlTopEvent.DataAvailable)
        self.set_command_tree(boss_node=self.normal_node)
        # let the normal localcontrol know its time to wake up
        self.normal_node_wakes_up()

    def scada_blind_actuator_actions(self) -> None:
        """
        Expects self.scada_blind_node as boss.  Heats with heat pump:
          - turns off store pump
          - iso valve open (valved to discharge)
          - turn hp failsafe to aquastat
        """
        self.turn_off_store_pump(command_node=self.scada_blind_node)
        self.valved_to_discharge_store(from_node=self.scada_blind_node)
        self.hp_failsafe_switch_to_aquastat(from_node=self.scada_blind_node)
        
    def backup_actuator_actions(self) -> None:
        """
        Expects command tree set already with self.backup_node as boss
          - turns off store pump
          - iso valve open (valved to discharge)
          - turns hp failsafe to aquastat and aquastat ctrl to boiler
        """
        self.turn_off_store_pump(command_node=self.backup_node)
        self.valved_to_discharge_store(from_node=self.backup_node)
        self.hp_failsafe_switch_to_aquastat(from_node=self.backup_node)
        self.aquastat_ctrl_switch_to_boiler(from_node=self.backup_node)

    def cold_override_actuator_actions(self) -> None:
        """
        Expects command tree set already with self.cold_override_node as boss
          - turns off store pump
          - iso valve open (valved to discharge)
          - turns hp failsafe and aquastat ctrl to scada: coming from
            InBackup or ScadaBlind, the heat pump is on its aquastat
          - turns on heat pump
        """
        self.turn_off_store_pump(command_node=self.cold_override_node)
        self.valved_to_discharge_store(from_node=self.cold_override_node)
        self.hp_failsafe_switch_to_scada(from_node=self.cold_override_node)
        self.aquastat_ctrl_switch_to_scada(from_node=self.cold_override_node)
        self.turn_on_hp(from_node=self.cold_override_node)

    def start(self) -> None:
        self._send_to(
            self.primary_scada,
            SingleMachineState(
                MachineHandle=self.node.handle,
                StateEnum=LocalControlTopState.enum_name(),
                State=self.top_state,
                UnixMs=int(time.time() * 1000),
            ),
        )
        if self.boiler_backup_monitor.enabled:
            self._send_to(self.primary_scada, ChannelSubscribe(ChannelName=HCN.oil_boiler_pwr))
        self.services.add_task(
            asyncio.create_task(self.main(), name="LocalControl keepalive")
        )

    def stop(self) -> None:
        self._stop_requested = True
        
    async def join(self):
        ...

    def process_message(self, message: Message) -> Result[bool, BaseException]:
        from_node = self.layout.node(message.Header.Src, None)
        if from_node is None:
            return Ok(True)
        match message.Payload:
            case ActuatorsReady():
                self.process_actuators_ready(from_node, message.Payload)
            case HouseCold():
                self.house_cold = True
                if self.top_state in (LocalControlTopState.Normal, LocalControlTopState.ScadaBlind):
                    self.trigger_system_cold_event()
            case HouseWarm():
                self.house_cold = False
                if self.top_state in self.COLD_STATES and self.may_leave_cold_state():
                    self.trigger_zones_at_setpoint_offpeak()
            case GoDormant():
                if len(self.my_actuators()) > 0:
                    raise Exception("LocalControl sent GoDormant with live actuators under it!")
                if self.top_state != LocalControlTopState.Dormant:
                    # TopGoDormant: Normal/InBackup/ColdOverride/ScadaBlind -> Dormant
                    self.trigger_top_event(cause=LocalControlTopEvent.TopGoDormant)
                    self.normal_node_goes_dormant()
            case WakeUp():
                try:
                    self.process_wake_up(from_node, message.Payload)
                except Exception as e:
                    self.log(f"Trouble with process_wake_up: {e}")
            case SingleReading():
                if message.Payload.ChannelName == HCN.oil_boiler_pwr:
                    self.boiler_backup_monitor.process_power(message.Payload.Value, time.monotonic())
            case SyncedReadings():
                if self.is_initializing():
                    # The scada refreshed latest_temperatures_f from this
                    # reading before forwarding it.
                    self.log(f"Buffer fresh: {self.buffer_fresh()}")
                    self.engage_brain()
        return Ok(True)

    def process_actuators_ready(self, from_node: ShNode, payload: ActuatorsReady) -> None:
        """Move to full send on startup"""
        if not self.actuators_ready:
            self.actuators_ready = True
            self.initialize_actuators()

    def process_wake_up(self, from_node: ShNode, payload: WakeUp) -> None:
        if self.top_state != LocalControlTopState.Dormant:
            return

        # Normal behavior: Dormant -> Normal
        self.trigger_top_event(LocalControlTopEvent.TopWakeUp)
        self.set_command_tree(boss_node=self.normal_node)
        # let normal node know its waking up
        self.normal_node_wakes_up()

