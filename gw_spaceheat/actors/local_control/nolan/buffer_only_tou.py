"""NolanBufferOnlyTou: the Nolan family's heating machine, charging the
buffer on the time-of-use schedule and leaving the store alone.

The state names the one plant decision the machine makes, the heat-pump
call: closed off-peak while the buffer band wants charge, open on-peak or
when the band is full. The band is a latch on two channels: buffer depth3
at or above the full threshold sets it, depth1 below the charge threshold
clears it, and it holds in between. Either channel stale beyond five
minutes blinds the band; the top machine then runs ScadaBlind, where the
scada-blind node drives the call on the schedule alone and the heat
pump's own limits stop it when the buffer is hot.

The postures are not states. Every zone is on its thermostat with the
scada relay open; the store circuit is closed; the iso valve is open.
All of it is commanded once, in the boot pass; the relay layer's
assert-then-verify holds the pins between commands.

The garage hack: with SCADA_GARAGE_SETPOINT_F set, the garage zone is
on the scada instead of its wall thermostat, and every check drives its
ops relay from the zone's room thermistor around that setpoint with a
GARAGE_DEADBAND_F band: closed below the band, open above it, held
inside it. A flatlined thermistor holds the last state and logs once
per episode; with no reading yet the call stays open.

The living room watch (living_rm.py) runs in the same check when
SCADA_LIVING_RM_AUTHORIZED_SETPOINT_F is set. The secondary pump
is hp-boss's, not this machine's: it follows the heat pump whoever
holds the tree.
"""

import asyncio
import time
from datetime import datetime, timedelta
from enum import auto
from typing import Optional, Sequence

from gwproactor import MonitoredName
from gwproactor.message import PatInternalWatchdogMessage
from gwproto import Message
from result import Ok, Result
from transitions import Machine

from actors.hp_boss.sensing import HP_TRAITS, HpTraits
from actors.hydronic.nolan import NolanHydronic
from actors.in_process_messages import HouseCold, HouseWarm
from actors.local_control.nolan.living_rm import LivingRmWatch
from actors.local_control.nolan.zone_hold import ZoneHold
from gwsproto.data_classes.sh_node import ShNode
from gwsproto.enums import (
    ChangeRelayState,
    ChangeValveState,
    ChangeZoneCallSource,
    LocalControlTopEvent,
    LocalControlTopState,
    NolanLcBufferOnlyState,
)
from gwsproto.enums.gw_str_enum import SemaEnum
from gwsproto.named_types import (
    ActuatorsReady,
    ElementBackup,
    GoDormant,
    NolanFamilyParams,
    SingleMachineState,
    WakeUp,
    ZoneCallCircuit,
)
from gwsproto.names.core.node_names import CoreNodeNames
from gwsproto.names.hydronic_spaceheat.channel_names import (
    HydronicSpaceheatChannelNames as HCN,
)
from gwsproto.names.hydronic_spaceheat.node_names import (
    HydronicSpaceheatNodeNames as HSNN,
)
from gwsproto.names.nolan.node_names import NolanNodeNames
from scada_app_interface import ScadaAppInterface


class NolanLcBufferOnlyEvent(SemaEnum):
    """The events that move the Nolan heating machine's call between the
    gw1.nolan.lc.buffer.only.state values; each transition reports its
    event as the SingleMachineState Cause. Local to this machine and not a
    published sema word."""

    Boot = auto()
    CallOn = auto()
    CallOff = auto()
    CallGoDormant = auto()
    CallWakeUp = auto()

    @classmethod
    def default(cls) -> "NolanLcBufferOnlyEvent":
        return cls.CallWakeUp

    @classmethod
    def values(cls) -> list[str]:
        return [elt.value for elt in cls]

    @classmethod
    def enum_name(cls) -> str:
        return "gw1.nolan.lc.buffer.only.event"

    @classmethod
    def enum_version(cls) -> str:
        return "000"


class NolanBufferOnlyTou(NolanHydronic):
    MAIN_LOOP_SLEEP_SECONDS = 300
    TOU_CHECK_S = 60.0
    BAND_LOG_S = 600
    GARAGE_ZONE = "garage"
    GARAGE_DEADBAND_F = 1.0

    REQUIRED_NODES = (
        NolanNodeNames.iso_valve_relay,
        NolanNodeNames.charge_valve_relay,
        HSNN.store_pump_relay,
        HSNN.hp_scada_ops_relay,
    )

    top_states = [
        LocalControlTopState.Dormant,
        LocalControlTopState.Normal,
        LocalControlTopState.ScadaBlind,
        LocalControlTopState.ColdOverride,
        LocalControlTopState.InBackup,
    ]
    top_transitions = [
        {
            "trigger": LocalControlTopEvent.SystemCold,
            "source": [LocalControlTopState.Normal, LocalControlTopState.ScadaBlind],
            "dest": LocalControlTopState.InBackup,
        },
        {
            "trigger": LocalControlTopEvent.CriticalZonesAtSetpointOffpeak,
            "source": LocalControlTopState.InBackup,
            "dest": LocalControlTopState.Normal,
        },
        {
            "trigger": LocalControlTopEvent.TopGoDormant,
            "source": LocalControlTopState.InBackup,
            "dest": LocalControlTopState.Dormant,
        },
        {
            "trigger": LocalControlTopEvent.SystemColdNoBackup,
            "source": [LocalControlTopState.Normal, LocalControlTopState.ScadaBlind],
            "dest": LocalControlTopState.ColdOverride,
        },
        {
            "trigger": LocalControlTopEvent.CriticalZonesAtSetpointOffpeak,
            "source": LocalControlTopState.ColdOverride,
            "dest": LocalControlTopState.Normal,
        },
        {
            "trigger": LocalControlTopEvent.TopGoDormant,
            "source": LocalControlTopState.ColdOverride,
            "dest": LocalControlTopState.Dormant,
        },
        {
            "trigger": LocalControlTopEvent.MissingData,
            "source": LocalControlTopState.Normal,
            "dest": LocalControlTopState.ScadaBlind,
        },
        {
            "trigger": LocalControlTopEvent.DataAvailable,
            "source": LocalControlTopState.ScadaBlind,
            "dest": LocalControlTopState.Normal,
        },
        {
            "trigger": LocalControlTopEvent.TopGoDormant,
            "source": LocalControlTopState.Normal,
            "dest": LocalControlTopState.Dormant,
        },
        {
            "trigger": LocalControlTopEvent.TopGoDormant,
            "source": LocalControlTopState.ScadaBlind,
            "dest": LocalControlTopState.Dormant,
        },
        {
            "trigger": LocalControlTopEvent.TopWakeUp,
            "source": LocalControlTopState.Dormant,
            "dest": LocalControlTopState.Normal,
        },
    ]

    call_states = NolanLcBufferOnlyState.values()
    call_transitions = [
        {
            "trigger": NolanLcBufferOnlyEvent.Boot,
            "source": NolanLcBufferOnlyState.Initializing,
            "dest": NolanLcBufferOnlyState.HpCallOff,
        },
        {
            "trigger": NolanLcBufferOnlyEvent.CallOn,
            "source": NolanLcBufferOnlyState.HpCallOff,
            "dest": NolanLcBufferOnlyState.HpCallOn,
        },
        {
            "trigger": NolanLcBufferOnlyEvent.CallOff,
            "source": NolanLcBufferOnlyState.HpCallOn,
            "dest": NolanLcBufferOnlyState.HpCallOff,
        },
        {
            "trigger": NolanLcBufferOnlyEvent.CallGoDormant,
            "source": [NolanLcBufferOnlyState.Initializing, NolanLcBufferOnlyState.HpCallOn, NolanLcBufferOnlyState.HpCallOff],
            "dest": NolanLcBufferOnlyState.Dormant,
        },
        {
            "trigger": NolanLcBufferOnlyEvent.CallWakeUp,
            "source": NolanLcBufferOnlyState.Dormant,
            "dest": NolanLcBufferOnlyState.Initializing,
        },
    ]

    def __init__(self, name: str, services: ScadaAppInterface):
        super().__init__(name, services)
        self._stop_requested: bool = False
        self.actuators_ready = False
        self.check_required_nodes(self.REQUIRED_NODES)
        family = self.ops.FamilyParams
        if not isinstance(family, NolanFamilyParams):
            raise ValueError(
                f"NolanBufferOnlyTou needs gw.nolan.family.params, got {family.TypeName}"
            )
        self.family: NolanFamilyParams = family
        hp_odu = self.required_node(HSNN.hp_odu).component
        if hp_odu is None:
            raise ValueError(f"{HSNN.hp_odu} has no component; cannot read its device type")
        device_type = hp_odu.gt.DeviceType
        self.traits: HpTraits = HP_TRAITS[device_type]
        self.zone_relays: list[tuple[ShNode, ShNode]] = [
            (
                self.required_node(c.FailsafeRelayNode),
                self.required_node(c.OpsRelayNode),
            )
            for c in sorted(
                self.layout.hydronic.ZoneCallCircuits or [],
                key=lambda c: c.CircuitPosition,
            )
        ]
        self.garage_setpoint_f: Optional[float] = self.settings.garage_setpoint_f
        self.garage: Optional[ZoneCallCircuit] = None
        if self.garage_setpoint_f is not None:
            garages = [
                c
                for c in self.layout.hydronic.ZoneCallCircuits or []
                if c.ServesZone == self.GARAGE_ZONE and c.TempChannelName is not None
            ]
            if len(garages) != 1:
                raise ValueError(
                    f"SCADA_GARAGE_SETPOINT_F is set but the layout has "
                    f"{len(garages)} zone call circuits serving "
                    f"{self.GARAGE_ZONE} with a temp channel; need exactly one"
                )
            self.garage = garages[0]
        self.garage_hold: Optional[ZoneHold] = (
            None if self.garage_setpoint_f is None
            else ZoneHold(self.garage_setpoint_f, self.GARAGE_DEADBAND_F)
        )
        # Whether the garage ops relay was last commanded closed.
        self.garage_calling: bool = False
        self.garage_stale_logged: bool = False
        self.living_rm: Optional[LivingRmWatch] = (
            LivingRmWatch(self) if self.settings.living_rm_authorized_setpoint_f is not None else None
        )
        self.buffer_full: bool = False
        self.next_band_log: Optional[datetime] = None
        # Whether the hp-boss was last commanded to a closed call.
        self.call_closed: Optional[bool] = None
        self.house_cold = False
        self.top_machine = Machine(
            model=self,
            states=NolanBufferOnlyTou.top_states,
            transitions=NolanBufferOnlyTou.top_transitions,
            initial=LocalControlTopState.Normal,
            send_event=True,
            model_attribute="top_state",
        )
        self.top_state: LocalControlTopState = LocalControlTopState.Normal
        self.call_machine = Machine(
            model=self,
            states=NolanBufferOnlyTou.call_states,
            transitions=NolanBufferOnlyTou.call_transitions,
            initial=NolanLcBufferOnlyState.Initializing,
            send_event=True,
            model_attribute="call_state",
        )
        self.call_state: NolanLcBufferOnlyState = NolanLcBufferOnlyState.Initializing
        self.set_command_tree(boss_node=self.normal_node)
        self.log(
            f"Starting NolanBufferOnlyTou in Normal (band "
            f"{self.family.BufferChargeF}-{self.family.BufferFullF} F, "
            f"call opens {self.traits.call_open_lead_s} s before on-peak, "
            f"for {device_type})"
        )
        if self.garage is not None:
            self.log(
                f"garage hack: {self.garage.Name} held at {self.garage_setpoint_f} F "
                f"from {self.garage.TempChannelName}, deadband {self.GARAGE_DEADBAND_F} F"
            )

    @property
    def normal_node(self) -> ShNode:
        return self.required_node(CoreNodeNames.local_control_normal)

    @property
    def element_relays(self) -> list[ShNode]:
        """The relays of the element backup the layout declares; none
        when it declares no backup or a boiler."""
        backup = self.layout.sema_layout.Hydronic.Backup
        if not isinstance(backup, ElementBackup):
            return []
        return [self.required_node(name) for name in backup.ElementRelayNames]

    @property
    def boss(self) -> ShNode:
        """The node commanding the plant: scada-blind while the band is
        blind, backup or cold-override while the house is cold, normal
        otherwise."""
        if self.top_state == LocalControlTopState.ScadaBlind:
            return self.layout.local_control_scada_blind_node
        if self.top_state == LocalControlTopState.InBackup:
            return self.layout.local_control_backup_node
        if self.top_state == LocalControlTopState.ColdOverride:
            return self.layout.local_control_cold_override_node
        return self.normal_node

    # ---- reporting ----

    def trigger_top_event(self, cause: LocalControlTopEvent) -> None:
        orig_state = self.top_state
        getattr(self, cause.value)()
        self._send_to(
            self.primary_scada,
            SingleMachineState(
                MachineHandle=self.node.handle,
                StateEnum=LocalControlTopState.enum_name(),
                State=self.top_state,
                UnixMs=int(time.time() * 1000),
                Cause=cause.value,
            ),
        )
        self.log(f"{cause}: {orig_state} -> {self.top_state}")

    def trigger_call_event(self, event: NolanLcBufferOnlyEvent) -> None:
        orig_state = self.call_state
        getattr(self, event.value)()
        self._send_to(
            self.primary_scada,
            SingleMachineState(
                MachineHandle=self.normal_node.handle,
                StateEnum=NolanLcBufferOnlyState.enum_name(),
                State=self.call_state,
                UnixMs=int(time.time() * 1000),
                Cause=event.value,
            ),
        )
        self.log(f"{event.value}: {orig_state} -> {self.call_state}")

    # ---- the band ----

    def update_band(self) -> None:
        """Set the latch when depth3 reaches the full threshold, clear it
        when depth1 falls below the charge threshold, hold otherwise. A
        blind band leaves the latch alone."""
        if not self.buffer_fresh():
            return
        top = self.channel_temperature(HCN.buffer.depth1)
        bottom = self.channel_temperature(HCN.buffer.depth3)
        if top is None or bottom is None:
            return
        if bottom.f >= self.family.BufferFullF:
            if not self.buffer_full:
                self.log(f"buffer full: depth3 {bottom.f:.1f} F; call held open")
            self.buffer_full = True
        elif top.f < self.family.BufferChargeF:
            if self.buffer_full:
                self.log(f"buffer wants charge: depth1 {top.f:.1f} F")
            self.buffer_full = False

    def log_band(self, now: datetime) -> None:
        """One line every BAND_LOG_S with the buffer against its band, so
        the log shows why the call is where it is between latch changes."""
        if self.next_band_log is not None and now < self.next_band_log:
            return
        self.next_band_log = now + timedelta(seconds=self.BAND_LOG_S)
        top = self.channel_temperature(HCN.buffer.depth1)
        bottom = self.channel_temperature(HCN.buffer.depth3)
        top_s = "n/a" if top is None else f"{top.f:.1f}"
        bottom_s = "n/a" if bottom is None else f"{bottom.f:.1f}"
        self.log(
            f"band: depth1 {top_s} F, depth3 {bottom_s} F "
            f"(charge below {self.family.BufferChargeF}, full at {self.family.BufferFullF}); "
            f"buffer_full={self.buffer_full}, offpeak={self.offpeak(now)}, "
            f"call {'closed' if self.call_closed else 'open'}, {self.call_state}"
        )

    def offpeak(self, now: datetime) -> bool:
        """Outside every on-peak window, and not within the heat pump's
        call-open lead of one opening; the lead pads the start of each
        window only, so the end is the tariff's own."""
        lead = timedelta(seconds=self.traits.call_open_lead_s)
        return not self.in_onpeak_window(now) and not self.in_onpeak_window(now + lead)

    # ---- the postures ----

    def command_call(self, closed: bool) -> None:
        if closed:
            self.turn_on_hp(from_node=self.boss)
        else:
            self.turn_off_hp(from_node=self.boss)
        self.call_closed = closed

    def boot(self) -> None:
        """The boot posture, commanded once the actuators are ready: zones
        on their thermostats, the store circuit closed, the backup elements
        open, the call open, the iso valve open. Initializing -> HpCallOff."""
        for failsafe, ops_relay in self.zone_relays:
            source = (
                ChangeZoneCallSource.SwitchToScada
                if self.garage is not None and failsafe.Name == self.garage.FailsafeRelayNode
                else ChangeZoneCallSource.SwitchToWallThermostat
            )
            self.send_state_command(failsafe, source.value, from_node=self.boss)
            self.send_state_command(
                ops_relay, ChangeRelayState.OpenRelay.value, from_node=self.boss
            )
        self.garage_calling = False
        if self.living_rm is not None:
            self.living_rm.boot()
        self.send_state_command(
            self.required_node(NolanNodeNames.charge_valve_relay),
            ChangeValveState.CloseValve.value,
            from_node=self.boss,
        )
        self.send_state_command(
            self.required_node(HSNN.store_pump_relay),
            ChangeRelayState.OpenRelay.value,
            from_node=self.boss,
        )
        self.command_elements(ChangeRelayState.OpenRelay)
        self.command_call(False)
        self.send_state_command(
            self.layout.iso_valve,
            ChangeValveState.OpenValve.value,
            from_node=self.boss,
        )
        self.trigger_call_event(NolanLcBufferOnlyEvent.Boot)

    # ---- the garage hack ----

    def check_garage(self) -> None:
        """Drive the garage ops relay from the zone's room thermistor:
        closed below setpoint - deadband/2, open above setpoint + deadband/2,
        held inside the band. A flatlined thermistor holds the last state
        and logs once per episode."""
        if self.garage is None or self.garage_setpoint_f is None:
            return
        channel = self.garage.TempChannelName
        assert channel is not None
        temp = self.channel_temperature(channel)
        if temp is None or not self.channel_is_live(channel):
            if not self.garage_stale_logged:
                self.log(
                    f"garage hack: {channel} has no live reading; call held "
                    f"{'closed' if self.garage_calling else 'open'}"
                )
                self.garage_stale_logged = True
            return
        self.garage_stale_logged = False
        assert self.garage_hold is not None
        wanted = self.garage_hold.wanted(temp.f, self.garage_calling)
        if wanted == self.garage_calling:
            return
        self.send_state_command(
            self.required_node(self.garage.OpsRelayNode),
            (ChangeRelayState.CloseRelay if wanted else ChangeRelayState.OpenRelay).value,
            from_node=self.boss,
        )
        self.garage_calling = wanted
        self.log(
            f"garage hack: {channel} {temp.f:.1f} F, setpoint {self.garage_setpoint_f} F; "
            f"call {'closed' if wanted else 'open'}"
        )

    # ---- the check, every TOU_CHECK_S ----

    def check(self, now: datetime) -> None:
        if not self.actuators_ready or self.top_state == LocalControlTopState.Dormant:
            return
        self.check_garage()
        if self.living_rm is not None:
            self.living_rm.check(now)
        fresh = self.buffer_fresh()
        if self.top_state == LocalControlTopState.Normal and not fresh:
            self.trigger_top_event(LocalControlTopEvent.MissingData)
            self.set_command_tree(boss_node=self.boss)
            self.trigger_call_event(NolanLcBufferOnlyEvent.CallGoDormant)
        elif self.top_state == LocalControlTopState.ScadaBlind and fresh:
            self.trigger_top_event(LocalControlTopEvent.DataAvailable)
            self.set_command_tree(boss_node=self.boss)
            self.trigger_call_event(NolanLcBufferOnlyEvent.CallWakeUp)
            self.boot()
        if self.top_state in self.COLD_STATES and not self.house_cold:
            self.leave_cold_state(now)
        if self.top_state == LocalControlTopState.Normal:
            self.update_band()
            self.log_band(now)
            wanted = self.offpeak(now) and not self.buffer_full
            if wanted and self.call_state == NolanLcBufferOnlyState.HpCallOff:
                self.command_call(True)
                self.trigger_call_event(NolanLcBufferOnlyEvent.CallOn)
            elif not wanted and self.call_state == NolanLcBufferOnlyState.HpCallOn:
                self.command_call(False)
                self.trigger_call_event(NolanLcBufferOnlyEvent.CallOff)
        elif self.top_state == LocalControlTopState.ScadaBlind:
            wanted = self.offpeak(now)
            if wanted != self.call_closed:
                self.command_call(wanted)

    # ---- the cold house, on the watch's word ----

    COLD_STATES = (LocalControlTopState.InBackup, LocalControlTopState.ColdOverride)

    def command_elements(self, state: ChangeRelayState) -> None:
        for relay in self.element_relays:
            self.send_state_command(relay, state.value, from_node=self.boss)

    def on_house_cold(self) -> None:
        """Normal or ScadaBlind -> InBackup when the house uses its backup
        when cold, else ColdOverride; the cold states need no band. The
        tree moves under the state's node and the call machine goes
        Dormant. In InBackup the call is open and the backup elements are
        closed; in ColdOverride the call is closed whatever the tariff.
        In any other state the message is noted and moves nothing."""
        self.house_cold = True
        if self.top_state not in (LocalControlTopState.Normal, LocalControlTopState.ScadaBlind):
            return
        if self.ops.UsesBackupWhenCold:
            self.trigger_top_event(LocalControlTopEvent.SystemCold)
        else:
            self.trigger_top_event(LocalControlTopEvent.SystemColdNoBackup)
        self.set_command_tree(boss_node=self.boss)
        if self.call_state != NolanLcBufferOnlyState.Dormant:
            self.trigger_call_event(NolanLcBufferOnlyEvent.CallGoDormant)
        if self.top_state == LocalControlTopState.InBackup:
            if self.call_closed:
                self.command_call(False)
            self.command_elements(ChangeRelayState.CloseRelay)
        else:
            self.command_call(True)

    def on_house_warm(self, now: datetime) -> None:
        self.house_cold = False
        if self.top_state in self.COLD_STATES:
            self.leave_cold_state(now)

    def leave_cold_state(self, now: datetime) -> None:
        """InBackup or ColdOverride -> Normal, off-peak only, through a
        boot, which opens the elements."""
        if not self.offpeak(now):
            return
        self.trigger_top_event(LocalControlTopEvent.CriticalZonesAtSetpointOffpeak)
        self.set_command_tree(boss_node=self.boss)
        self.trigger_call_event(NolanLcBufferOnlyEvent.CallWakeUp)
        self.boot()

    # ---- messages ----

    def on_actuators_ready(self) -> None:
        if not self.actuators_ready:
            self.actuators_ready = True
            self.boot()

    def go_dormant(self) -> None:
        if len(self.my_actuators()) > 0:
            raise Exception("LocalControl sent GoDormant with live actuators under it!")
        if self.top_state != LocalControlTopState.Dormant:
            self.trigger_top_event(LocalControlTopEvent.TopGoDormant)
        if self.call_state != NolanLcBufferOnlyState.Dormant:
            self.trigger_call_event(NolanLcBufferOnlyEvent.CallGoDormant)

    def wake_up(self) -> None:
        """A released tree is re-booted, never resumed."""
        if self.top_state != LocalControlTopState.Dormant:
            return
        self.trigger_top_event(LocalControlTopEvent.TopWakeUp)
        self.set_command_tree(boss_node=self.normal_node)
        self.trigger_call_event(NolanLcBufferOnlyEvent.CallWakeUp)
        self.boot()

    def process_message(self, message: Message) -> Result[bool, BaseException]:
        from_node = self.layout.node(message.Header.Src, None)
        if from_node is None:
            self.log("Not processing message from message.Header.Src - no Node!")
            return Ok(True)
        payload = message.Payload
        match payload:
            case ActuatorsReady():
                self.on_actuators_ready()
            case GoDormant():
                self.go_dormant()
            case WakeUp():
                self.wake_up()
            case HouseCold():
                self.on_house_cold()
            case HouseWarm():
                self.on_house_warm(datetime.now(self.timezone))
        return Ok(True)

    # ---- lifecycle ----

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
        self.services.add_task(
            asyncio.create_task(self.main(), name="NolanBufferOnlyTou keepalive")
        )
        self.services.add_task(
            asyncio.create_task(self.tou_loop(), name="NolanBufferOnlyTou tou")
        )

    def stop(self) -> None:
        self._stop_requested = True

    async def join(self):
        ...

    def init(self) -> None:
        ...

    @property
    def monitored_names(self) -> Sequence[MonitoredName]:
        return [MonitoredName(self.name, self.MAIN_LOOP_SLEEP_SECONDS * 2.1)]

    async def main(self):
        while not self._stop_requested:
            self._send(PatInternalWatchdogMessage(src=self.name))
            await asyncio.sleep(self.MAIN_LOOP_SLEEP_SECONDS)

    async def tou_loop(self) -> None:
        while not self._stop_requested:
            await asyncio.sleep(self.TOU_CHECK_S)
            try:
                self.check(datetime.now(self.timezone))
            except Exception as e:  # noqa: BLE001
                self.log(f"NolanBufferOnlyTou check failed: {e}")
