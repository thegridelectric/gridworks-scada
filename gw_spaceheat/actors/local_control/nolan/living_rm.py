"""The living room setpoint watch: the fan coil answers a raised floor
dial, the scada caps the room at the authorized setpoint plus an adder.

TEMPORARY HACK. This module and its .env constants are replaced by the
thermostat design, Linear OPS-757 (thermostat-and-zone-control), which
puts the raise in the layout's zone thermostat word, has the learned
setpoint trigger on the rising edge, and gives the homeowner a UI in
place of the glitch.

Spruce's living room has two zone call circuits on their own mechanical
dials: the radiant floor (the zone's primary circuit, with the room
thermistor) and a fan coil. The watch runs inside the Nolan heating
machine's check and is on only when SCADA_LIVING_RM_AUTHORIZED_SETPOINT_F
is set. Its states:

  DialHasZone  Both circuits on their dials; the scada watches. A floor
               call with the room at least raise_f above the dial's
               learned setpoint (the room at its last call-off, the
               zone's setpoint channel) means the dial was turned up, and
               so does a call with the room at the cap, whatever the
               learned setpoint says: -> FanAssist, with a Warning glitch
               (at most one an hour). With no learned setpoint yet (none
               before the first call-off after boot) the watch does
               nothing. The authorized setpoint plays no part here: a
               dial resting above it, calling where its learned setpoint
               says, is not a raise.
  FanAssist    The fan coil is on the scada and follows the floor's call,
               capped at authorized + adder; the floor stays on its dial.
               Room at the cap -> Capped, with a Critical glitch (at most
               one an hour). Floor call off for RELEASE_MIN -> DialHasZone
               (the dial is satisfied below the cap).
  Capped       The scada holds both circuits. Two-stage hold: the floor
               targets cap - floor_step with a 0.1 F deadband; the fan
               coil cuts in only when the room sags fancoil_cutin below
               the cap and goes off at the cap. As the slab warms the
               room stops sagging and the fan coil drops out on its own.
               Every PROBE_PERIOD the floor goes back to its dial for one
               check: -> Probing.
  Probing      The dial has the floor for one check. Dial calling -> the
               dial is still above the cap -> Capped again. Dial idle ->
               the dial is satisfied -> DialHasZone, fan coil off. No
               fresh call reading within PROBE_MAX -> Capped (safe).

The raise, adder, floor step and fan coil cut-in are .env constants for
now. Every relay change and every state
change is logged with room, floor and the floor-room gap, so the first
cold-weather episode gives the data to fit the floor step to heat loss.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from enum import Enum
from typing import TYPE_CHECKING, Optional

from actors.local_control.nolan.zone_hold import ZoneHold
from gwsproto.data_classes.derived_channel import DerivedChannel
from gwsproto.enums import ChangeRelayState, ChangeZoneCallSource, GwZoneEmitterType, LogLevel
from gwsproto.named_types import Glitch, ZoneCallCircuit

if TYPE_CHECKING:
    from actors.local_control.nolan.buffer_only_tou import NolanBufferOnlyTou


class LivingRmState(str, Enum):
    DialHasZone = "DialHasZone"
    FanAssist = "FanAssist"
    Capped = "Capped"
    Probing = "Probing"


class LivingRmWatch:
    ZONE = "living-rm"
    FLOOR_HOLD_DEADBAND_F = 0.1
    RELEASE_MIN = timedelta(minutes=15)
    PROBE_PERIOD = timedelta(minutes=30)
    PROBE_MAX = timedelta(minutes=3)
    GLITCH_SPACING = timedelta(hours=1)

    def __init__(self, machine: "NolanBufferOnlyTou") -> None:
        self.m = machine
        s = machine.settings
        assert s.living_rm_authorized_setpoint_f is not None
        self.authorized_f: float = s.living_rm_authorized_setpoint_f
        self.raise_f: float = s.living_rm_raise_f
        self.adder_f: float = s.living_rm_adder_f
        self.floor_step_f: float = s.living_rm_floor_step_f
        self.fancoil_cutin_f: float = s.living_rm_fancoil_cutin_f
        if not (0 < self.raise_f and 0 < self.adder_f):
            raise ValueError("living room raise and adder must be positive")
        if not (0 <= self.floor_step_f < self.fancoil_cutin_f):
            raise ValueError(
                f"living room floor step {self.floor_step_f} must sit below the "
                f"fan coil cut-in {self.fancoil_cutin_f}, or the fan coil never drops out"
            )
        circuits = machine.layout.hydronic.ZoneCallCircuits or []
        floors = [
            c for c in circuits
            if c.ServesZone == self.ZONE and c.EmitterType == GwZoneEmitterType.RadiantSlab
            and c.TempChannelName is not None
        ]
        fancoils = [
            c for c in circuits
            if c.ServesZone == self.ZONE and c.EmitterType == GwZoneEmitterType.FanCoil
        ]
        if len(floors) != 1 or len(fancoils) != 1:
            raise ValueError(
                f"SCADA_LIVING_RM_AUTHORIZED_SETPOINT_F is set but the layout has "
                f"{len(floors)} radiant circuits with a temp channel and {len(fancoils)} "
                f"fan coil circuits serving {self.ZONE}; need one of each"
            )
        self.floor: ZoneCallCircuit = floors[0]
        self.fancoil: ZoneCallCircuit = fancoils[0]
        if self.floor.SetpointChannelName is None:
            raise ValueError(f"the {self.ZONE} floor circuit has no setpoint channel to detect a raise against")
        self.learned_channel: str = self.floor.SetpointChannelName
        self.heat_call: DerivedChannel = self.heat_call_channel(self.floor.WhitewireChannelName)
        self.state = LivingRmState.DialHasZone
        self.fancoil_on = False
        self.floor_on = False  # the scada's floor call, meaningful in Capped
        self.floor_hold = ZoneHold(self.cap_f - self.floor_step_f, self.FLOOR_HOLD_DEADBAND_F)
        self.fancoil_hold = ZoneHold(self.cap_f - self.fancoil_cutin_f / 2, self.fancoil_cutin_f)
        self.call_off_since: Optional[datetime] = None
        self.capped_since: Optional[datetime] = None
        self.probe_started: Optional[datetime] = None
        self.last_glitch: dict[str, datetime] = {}
        self.m.log(
            f"living rm watch: {self.floor.Name} (dial) and {self.fancoil.Name} (fan coil) "
            f"from {self.floor.TempChannelName} and {self.heat_call.Name}; a raise is a call "
            f"{self.raise_f} F above {self.learned_channel}; authorized {self.authorized_f} F, cap "
            f"{self.cap_f} F, floor hold {self.floor_hold.on_below_f:.2f}-{self.floor_hold.off_above_f:.2f} F, "
            f"fan coil cut-in below {self.fancoil_hold.on_below_f:.2f} F, off above {self.fancoil_hold.off_above_f:.2f} F"
        )

    @property
    def cap_f(self) -> float:
        return self.authorized_f + self.adder_f

    def heat_call_channel(self, whitewire: str) -> DerivedChannel:
        for dc in self.m.layout.derived_channels.values():
            if dc.Strategy == "heat-call" and list(dc.InputChannelNames) == [whitewire]:
                return dc
        raise ValueError(f"no heat-call derived channel reads {whitewire}")

    # ---- readings ----

    def room_f(self) -> Optional[float]:
        name = self.floor.TempChannelName
        assert name is not None
        if not self.m.channel_is_live(name):
            return None
        t = self.m.channel_temperature(name)
        return None if t is None else t.f

    def learned_f(self) -> Optional[float]:
        """The dial's learned setpoint, the room at its last call-off;
        None before the first call-off after boot."""
        t = self.m.channel_temperature(self.learned_channel)
        return None if t is None else t.f

    def floor_f(self) -> Optional[float]:
        name = self.floor.FloorTempChannelName
        if name is None:
            return None
        t = self.m.channel_temperature(name)
        return None if t is None else t.f

    def dial_calling(self, since: Optional[datetime] = None) -> Optional[bool]:
        """The floor dial's call from the heat-call derived channel; None
        when there is no live reading, or none taken after `since`."""
        if self.m.data.flatlined(self.heat_call):
            return None
        read_ms = self.m.data.latest_read_unix_ms(self.heat_call.Name)
        if since is not None and (read_ms is None or read_ms / 1000 < since.timestamp()):
            return None
        return self.m.data.latest_value(self.heat_call.Name) == 1

    # ---- actuation ----

    def command(self, node_name: str, event: str) -> None:
        self.m.send_state_command(self.m.required_node(node_name), event, from_node=self.m.boss)

    def fancoil_to_scada(self) -> None:
        self.command(self.fancoil.FailsafeRelayNode, ChangeZoneCallSource.SwitchToScada.value)

    def fancoil_to_dial(self) -> None:
        self.set_fancoil(False)
        self.command(self.fancoil.FailsafeRelayNode, ChangeZoneCallSource.SwitchToWallThermostat.value)

    def floor_to_scada(self) -> None:
        self.command(self.floor.FailsafeRelayNode, ChangeZoneCallSource.SwitchToScada.value)
        self.command(self.floor.OpsRelayNode, ChangeRelayState.OpenRelay.value)
        self.floor_on = False

    def floor_to_dial(self) -> None:
        self.command(self.floor.OpsRelayNode, ChangeRelayState.OpenRelay.value)
        self.floor_on = False
        self.command(self.floor.FailsafeRelayNode, ChangeZoneCallSource.SwitchToWallThermostat.value)

    def set_fancoil(self, on: bool) -> None:
        if on == self.fancoil_on:
            return
        self.command(
            self.fancoil.OpsRelayNode,
            (ChangeRelayState.CloseRelay if on else ChangeRelayState.OpenRelay).value,
        )
        self.fancoil_on = on
        self.log(f"fan coil {'on' if on else 'off'}")

    def set_floor(self, on: bool) -> None:
        if on == self.floor_on:
            return
        self.command(
            self.floor.OpsRelayNode,
            (ChangeRelayState.CloseRelay if on else ChangeRelayState.OpenRelay).value,
        )
        self.floor_on = on
        self.log(f"floor call {'closed' if on else 'open'}")

    def log(self, what: str) -> None:
        room = self.room_f()
        floor = self.floor_f()
        gap = "n/a" if room is None or floor is None else f"{floor - room:.1f}"
        room_s = "n/a" if room is None else f"{room:.2f}"
        floor_s = "n/a" if floor is None else f"{floor:.1f}"
        self.m.log(
            f"living rm [{self.state.value}] {what}; room {room_s} F, floor {floor_s} F, "
            f"gap {gap} F, authorized {self.authorized_f}, cap {self.cap_f}"
        )

    def glitch(self, now: datetime, level: LogLevel, summary: str, details: str) -> None:
        last = self.last_glitch.get(summary)
        if last is not None and now - last < self.GLITCH_SPACING:
            return
        self.last_glitch[summary] = now
        self.m._send_to(
            self.m.layout.ltn,
            Glitch(
                FromGNodeAlias=self.m.layout.scada_g_node_alias,
                Node=self.m.node.Name,
                Type=level,
                Summary=summary,
                Details=details,
            ),
        )

    def enter(self, state: LivingRmState, why: str) -> None:
        was = self.state
        self.state = state
        self.log(f"{was.value} -> {state.value}: {why}")

    # ---- the check ----

    def boot(self) -> None:
        """The machine's boot posture put every zone on its dial; the
        watch starts over from there."""
        self.state = LivingRmState.DialHasZone
        self.fancoil_on = False
        self.floor_on = False
        self.call_off_since = None
        self.capped_since = None
        self.probe_started = None

    def check(self, now: datetime) -> None:
        room = self.room_f()
        match self.state:
            case LivingRmState.DialHasZone:
                self.check_dial_has_zone(now, room)
            case LivingRmState.FanAssist:
                self.check_fan_assist(now, room)
            case LivingRmState.Capped:
                self.check_capped(now, room)
            case LivingRmState.Probing:
                self.check_probing(now)

    def check_dial_has_zone(self, now: datetime, room: Optional[float]) -> None:
        if room is None or not self.dial_calling():
            return
        learned = self.learned_f()
        if room >= self.cap_f:
            why = f"floor dial calling with the room at {room:.2f} F, at the cap {self.cap_f}"
        elif learned is not None and room >= learned + self.raise_f:
            why = f"floor dial calling with the room at {room:.2f} F, {room - learned:.2f} above its learned setpoint {learned:.2f}"
        else:
            return
        self.enter(LivingRmState.FanAssist, why)
        self.fancoil_to_scada()
        self.set_fancoil(room < self.cap_f)
        self.call_off_since = None
        self.glitch(
            now,
            LogLevel.Warning,
            "living-rm-dial-raised",
            f"The living room floor dial was turned up: calling with the room at {room:.2f} F, "
            f"learned setpoint {'n/a' if learned is None else f'{learned:.2f}'} F. "
            f"Fan coil engaged; the room is capped at {self.cap_f} F (authorized {self.authorized_f} F).",
        )

    def check_fan_assist(self, now: datetime, room: Optional[float]) -> None:
        calling = self.dial_calling()
        if room is not None and room >= self.cap_f:
            self.enter(LivingRmState.Capped, f"room {room:.2f} F at the cap")
            self.floor_to_scada()
            self.set_fancoil(False)
            self.capped_since = now
            self.glitch(
                now,
                LogLevel.Critical,
                "living-rm-capped",
                f"The living room reached the cap {self.cap_f} F (room {room:.2f} F). The scada holds "
                f"the floor and fan coil below the cap until the dial is satisfied there.",
            )
            return
        if calling is None:
            return
        if calling:
            self.call_off_since = None
            self.set_fancoil(room is not None and room < self.cap_f)
            return
        self.set_fancoil(False)
        if self.call_off_since is None:
            self.call_off_since = now
        elif now - self.call_off_since >= self.RELEASE_MIN:
            self.enter(LivingRmState.DialHasZone, "floor dial satisfied below the cap")
            self.fancoil_to_dial()

    def check_capped(self, now: datetime, room: Optional[float]) -> None:
        assert self.capped_since is not None
        if now - self.capped_since >= self.PROBE_PERIOD:
            self.enter(LivingRmState.Probing, "handing the floor to its dial for one check")
            self.set_fancoil(False)
            self.floor_to_dial()
            self.probe_started = now
            return
        self.set_floor(self.floor_hold.wanted(room, self.floor_on))
        self.set_fancoil(self.fancoil_hold.wanted(room, self.fancoil_on))

    def check_probing(self, now: datetime) -> None:
        assert self.probe_started is not None
        calling = self.dial_calling(since=self.probe_started)
        if calling is None:
            if now - self.probe_started < self.PROBE_MAX:
                return
            self.enter(LivingRmState.Capped, "no fresh dial reading during the probe; holding")
        elif calling:
            self.enter(LivingRmState.Capped, "floor dial still calling at the cap")
        else:
            self.enter(LivingRmState.DialHasZone, "floor dial satisfied at the cap")
            self.fancoil_to_dial()
            return
        self.floor_to_scada()
        self.capped_since = now
