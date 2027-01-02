import time
from datetime import datetime, timedelta
from typing import Optional

from actors.hydronic.shared import near_term_rswt_f
from actors.local_control.house0.tou_base import LocalControlTouBase
from gwsproto.enums import (
    LocalControlAllTanksEvent, LocalControlAllTanksState, LocalControlTopState,
    SeasonalStorageMode
)
from gwsproto.named_types import SingleMachineState
from gwsproto.names.hydronic_spaceheat.channel_names import HydronicSpaceheatChannelNames as HCN
from transitions import Machine

from scada_app_interface import ScadaAppInterface

STORE_AND_BUFFER_COLD = "store-and-buffer-cold"
HP_SENSED_OFF = "hp-sensed-off"


class AllTanksManualHpLocalControl(LocalControlTouBase):
    """House0 AllTanks heating for a heat pump that a person starts by hand.

    The call relay can stop the unit (opening it turns the heat pump off)
    but cannot start it; a person starts it from the unit's screen, and it
    then runs whatever the relay's posture. So the machine has two halves,
    told apart by the unit's power draw (hp-odu-pwr plus hp-idu-pwr):

    HpOn states, the call closed: the heat pump heats the buffer while it
    is empty and the store while it is full, with no warm-up wait. No
    charge starts while the unit is in a defrost (the outdoor unit under
    DEFROST_ODU_W); a running one is left alone. A charge runs until the buffer is empty by
    CHARGE_END_MARGIN_F under the near-term RSWT, so the store gets the
    whole of a charge and the buffer refills in the half hour after; no
    charge starts, and a running one ends, in the PRE_PEAK_BUFFER_S before
    an on-peak window opens, so the unit heats the buffer until the peak.
    The store is hot at the last store tank's top at STORE_HOT_F or the
    water returning to the heat pump at MAX_EWT_F; a hot store ends the
    charge and the unit heats the buffer, and the call opens once the
    buffer is full. The call also opens, and the machine moves to the
    HpOff half, when an on-peak window opens (the transition into it, so
    a unit started by hand during a peak keeps running) and when the draw
    has stayed under OFF_BELOW_W for longer than OFF_HOLD_S, which
    outlasts the unit's defrost dips and its own short cut-outs.

    HpOff states, the call open: the store discharges into the buffer
    while the buffer is empty and the store is useful (its first tank's
    top more than STORE_MARGIN_F over the buffer top), and stops when the
    buffer is full or the store is spent. With the buffer empty and the
    store spent the machine raises one Critical glitch per spell and
    holds; the oil boiler comes on only through the cold watch's
    HouseCold, the base's InBackup, left as soon as the house is warm
    whatever the peak. A draw over ON_ABOVE_W on ON_PASSES consecutive
    passes, ON_SETTLE_S or more after the call opened, is the unit
    started by hand: the call closes again so the next peak can stop it,
    and the HpOn half resumes.

    Actuator init never turns the heat pump off: a unit running across a
    restart keeps running, and hp-boss boots with the call closed. The
    states and events are those of the AllTanks machine; their
    OnPeak/OffPeak names say nothing here, and the journal's causes are
    read through the table in `transitions`.
    """
    TURNS_HP_OFF_AT_ONPEAK_INIT = False
    STORE_HOT_F = 180
    """The top of the last store tank at which the store is hot."""
    MAX_EWT_F = 165
    """Water returning to the heat pump at which the store is hot, whatever
    the tank tops read. At full output the unit's lift is 23 to 28 F, so
    this return puts leaving water at the unit's own 182 to 188 F
    compressor limit; the unit stops itself first there."""
    DEFROST_ODU_W = 2000
    """Outdoor-unit draw under which the unit is defrosting while it
    runs: in a defrost the LG's odu falls to 1.3 to 2.0 kW while its idu
    rises to 3 to 6 kW; throttled against a full buffer the odu holds
    3.2 to 4 kW. No store charge starts in a defrost: the two stops the
    unit made on its own (2026-12-30 05:50, 2027-01-01 08:31) followed a
    charge that began in one."""
    CHARGE_END_MARGIN_F = 5.0
    """How far under the near-term RSWT the buffer top falls before a
    store charge ends; the base's buffer-empty line is RSWT itself."""
    PRE_PEAK_BUFFER_S = 3600
    """How long before an on-peak window opens the unit heats the buffer
    alone: the buffer has refilled in 30 to 60 min after a charge."""
    STORE_MARGIN_F = 5.4
    """The first store tank's top over the buffer top at which a discharge
    starts."""
    OFF_BELOW_W = 500
    """Total draw under which the unit may be off: settled off it draws 40
    to 112 W, its own pump alone 340 to 430 W; the deepest dip seen while
    running was 612 W (beech journal, 2026-12-30 to 2027-01-01)."""
    OFF_HOLD_S = 300
    """How long the draw stays under OFF_BELOW_W before the unit is off:
    longer than a defrost dip and than the unit's 4-minute self cut-outs."""
    ON_ABOVE_W = 2000
    """Total draw over which the unit is running; its throttled floor is
    about 4250 W."""
    ON_PASSES = 2
    """Consecutive passes over ON_ABOVE_W that make the unit on."""
    ON_SETTLE_S = 180
    """How long after the call opens before a draw counts as a start by
    hand: the unit stops within a minute of the call opening."""

    states = LocalControlAllTanksState.values()

    transitions = [
            # Initializing: by the unit's draw, then the buffer
            {"trigger": "OffPeakBufferEmpty", "source": "Initializing", "dest": "HpOnStoreOff"},
            {"trigger": "OffPeakBufferFullStorageNotReady", "source": "Initializing", "dest": "HpOnStoreOff"},
            {"trigger": "OffPeakBufferFullStorageReady", "source": "Initializing", "dest": "HpOffStoreOff"},
            # HP on, store off ========================== HP -> buffer
            {"trigger": "OffPeakBufferFullStorageNotReady", "source": "HpOnStoreOff", "dest": "HpOnStoreCharge"},
            {"trigger": "OffPeakBufferFullStorageReady", "source": "HpOnStoreOff", "dest": "HpOffStoreOff"},
            {"trigger": "OnPeakStart", "source": "HpOnStoreOff", "dest": "HpOffStoreOff"},
            # HP on, store charging ===================== HP -> store
            {"trigger": "OffPeakBufferEmpty", "source": "HpOnStoreCharge", "dest": "HpOnStoreOff"},
            {"trigger": "OffPeakStorageReady", "source": "HpOnStoreCharge", "dest": "HpOnStoreOff"},
            {"trigger": "OnPeakStart", "source": "HpOnStoreCharge", "dest": "HpOffStoreOff"},
            # HP off, store off ========================= waiting on the store or a hand
            {"trigger": "OnPeakBufferEmpty", "source": "HpOffStoreOff", "dest": "HpOffStoreDischarge"},
            {"trigger": "OffPeakStart", "source": "HpOffStoreOff", "dest": "HpOnStoreOff"},
            # HP off, store discharging ================= store -> buffer
            {"trigger": "OnPeakBufferFull", "source": "HpOffStoreDischarge", "dest": "HpOffStoreOff"},
            {"trigger": "OnPeakStorageColderThanBuffer", "source": "HpOffStoreDischarge", "dest": "HpOffStoreOff"},
            {"trigger": "OffPeakStart", "source": "HpOffStoreDischarge", "dest": "HpOnStoreOff"},
        ] + [
                {"trigger": "GoDormant", "source": state, "dest": "Dormant"}
                for state in states if state != "Dormant"
        ] + [{"trigger": "WakeUp", "source": "Dormant", "dest": "Initializing"}]
    """OnPeakStart is the call opening: a peak opening or the unit sensed
    off; OffPeakBufferFullStorageReady is the call opening on a hot store
    and a full buffer. OffPeakStorageReady ends a charge on a hot store.
    OffPeakBufferEmpty ends a charge on the buffer empty by the margin or
    a peak coming. OffPeakStart is the unit sensed running with the call
    open: a start by hand."""

    def __init__(self, name: str, services: ScadaAppInterface):
        super().__init__(name, services)
        if self.ops.FamilyParams.SeasonalStorageMode != SeasonalStorageMode.AllTanks:
            raise Exception(f"Expect AllTanks LocalControl, got {self.ops.FamilyParams.SeasonalStorageMode}")
        tanks = self.layout.store_tanks
        if not tanks:
            raise Exception("AllTanksManualHp needs a store tank to read the store's tops from")
        self.store_top_channel: str = tanks[min(tanks)].depth1
        """The first store tank's top: the hot end on discharge."""
        self.last_tank_top_channel: str = tanks[max(tanks)].depth1
        """The last store tank's top: the last to warm on a charge."""

        self.machine = Machine(
            model=self,
            states=AllTanksManualHpLocalControl.states,
            transitions=AllTanksManualHpLocalControl.transitions,
            initial=LocalControlAllTanksState.Initializing,
            send_event=True,
        )
        self.state: LocalControlAllTanksState = LocalControlAllTanksState.Initializing
        self.was_onpeak: Optional[bool] = None
        """The peak at the previous pass; None before the first."""
        self.low_draw_since_s: Optional[float] = None
        """When the draw was first read under OFF_BELOW_W in this HpOn spell."""
        self.high_draw_passes: int = 0
        """Consecutive passes with the draw over ON_ABOVE_W in this HpOff spell."""
        self.call_opened_s: Optional[float] = None
        """When the machine last opened the call; None while it is closed."""
        self.cold_store_reported: bool = False
        """Whether this spell of buffer empty and store spent has its glitch."""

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

    def leaves_cold_state(self) -> bool:
        """InBackup returns to Normal as soon as the house is warm; the
        peak says nothing."""
        return not self.house_cold

    def hp_on(self) -> bool:
        return "HpOn" in self.state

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

        onpeak = self.is_onpeak()
        peak_opening = self.was_onpeak is False and onpeak
        self.was_onpeak = onpeak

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
                if self.hp_sensed_off_now():
                    self.log("Initializing with the heat pump drawing nothing: HpOff")
                    self.trigger_normal_event(LocalControlAllTanksEvent.OffPeakBufferFullStorageReady)
                elif self.is_buffer_empty():
                    self.trigger_normal_event(LocalControlAllTanksEvent.OffPeakBufferEmpty)
                else:
                    self.trigger_normal_event(LocalControlAllTanksEvent.OffPeakBufferFullStorageNotReady)

            elif self.state == LocalControlAllTanksState.HpOnStoreOff:
                if peak_opening:
                    self.log("On-peak opening: turning the heat pump off")
                    self.trigger_normal_event(LocalControlAllTanksEvent.OnPeakStart)
                elif self.hp_sensed_off():
                    self.trigger_normal_event(LocalControlAllTanksEvent.OnPeakStart)
                elif self.is_buffer_full():
                    if self.is_store_hot():
                        self.trigger_normal_event(LocalControlAllTanksEvent.OffPeakBufferFullStorageReady)
                    elif self.peak_opens_soon():
                        self.log("On-peak within the hour: heating the buffer, no store charge")
                    elif self.odu_in_defrost():
                        self.log("Outdoor unit in defrost: no store charge starts")
                    else:
                        self.trigger_normal_event(LocalControlAllTanksEvent.OffPeakBufferFullStorageNotReady)

            elif self.state == LocalControlAllTanksState.HpOnStoreCharge:
                if peak_opening:
                    self.log("On-peak opening: turning the heat pump off")
                    self.trigger_normal_event(LocalControlAllTanksEvent.OnPeakStart)
                elif self.hp_sensed_off():
                    self.trigger_normal_event(LocalControlAllTanksEvent.OnPeakStart)
                elif self.peak_opens_soon():
                    self.log("On-peak within the hour: ending the store charge for the buffer")
                    self.trigger_normal_event(LocalControlAllTanksEvent.OffPeakBufferEmpty)
                elif self.buffer_empty_by_margin():
                    self.trigger_normal_event(LocalControlAllTanksEvent.OffPeakBufferEmpty)
                elif self.is_store_hot():
                    self.trigger_normal_event(LocalControlAllTanksEvent.OffPeakStorageReady)

            elif self.state == LocalControlAllTanksState.HpOffStoreOff:
                if self.hp_sensed_on():
                    self.trigger_normal_event(LocalControlAllTanksEvent.OffPeakStart)
                elif self.is_buffer_empty():
                    if self.store_useful():
                        self.trigger_normal_event(LocalControlAllTanksEvent.OnPeakBufferEmpty)
                    elif self.readings_present():
                        self.report_cold_store()

            elif self.state == LocalControlAllTanksState.HpOffStoreDischarge:
                if self.hp_sensed_on():
                    self.trigger_normal_event(LocalControlAllTanksEvent.OffPeakStart)
                elif self.is_buffer_full():
                    self.trigger_normal_event(LocalControlAllTanksEvent.OnPeakBufferFull)
                elif self.store_spent():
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
            self.call_opened_s = None
            self.low_draw_since_s = None
        if "HpOff" not in previous_state and "HpOff" in self.state:
            self.turn_off_hp(from_node=self.normal_node)
            self.call_opened_s = time.time()
            self.high_draw_passes = 0
        if "StoreDischarge" in self.state:
            self.turn_on_store_pump(command_node=self.normal_node)
        else:
            self.turn_off_store_pump(command_node=self.normal_node)
        if "StoreCharge" in self.state:
            self.valved_to_charge_store(from_node=self.normal_node)
        else:
            self.valved_to_discharge_store(from_node=self.normal_node)
        if self.store_useful() or self.hp_on():
            self.cold_store_reported = False

    # --- the unit's draw ----------------------------------------------------

    def hp_sensed_off_now(self) -> bool:
        """The draw reads under OFF_BELOW_W now. False without a live draw."""
        total = self.total_hp_pwr_w()
        return total is not None and total < self.OFF_BELOW_W

    def hp_sensed_off(self) -> bool:
        """In an HpOn state: the draw has read under OFF_BELOW_W for longer
        than OFF_HOLD_S. One Warning glitch when it has."""
        now_s = time.time()
        if not self.hp_sensed_off_now():
            self.low_draw_since_s = None
            return False
        if self.low_draw_since_s is None:
            self.low_draw_since_s = now_s
            return False
        held_s = now_s - self.low_draw_since_s
        if held_s <= self.OFF_HOLD_S:
            self.log(f"Heat pump drawing under {self.OFF_BELOW_W} W for {int(held_s)} s")
            return False
        self.send_warning(
            HP_SENSED_OFF,
            f"Heat pump total draw {self.total_hp_pwr_w()} W, under {self.OFF_BELOW_W} W "
            f"for {int(held_s)} s with the call closed: the unit has stopped. Opening the call; "
            "the house runs on the store until the unit is started by hand.",
        )
        self.low_draw_since_s = None
        return True

    def hp_sensed_on(self) -> bool:
        """In an HpOff state: the draw over ON_ABOVE_W on ON_PASSES
        consecutive passes, ON_SETTLE_S or more after the call opened. A
        call opened before this process started counts as settled."""
        if self.call_opened_s is not None and time.time() - self.call_opened_s < self.ON_SETTLE_S:
            self.high_draw_passes = 0
            return False
        total = self.total_hp_pwr_w()
        if total is None or total <= self.ON_ABOVE_W:
            self.high_draw_passes = 0
            return False
        self.high_draw_passes += 1
        if self.high_draw_passes < self.ON_PASSES:
            self.log(f"Heat pump drawing {total} W with the call open ({self.high_draw_passes} pass)")
            return False
        self.log(f"Heat pump drawing {total} W with the call open: started by hand, closing the call")
        self.high_draw_passes = 0
        return True

    # --- the peak and the charge ------------------------------------------

    def peak_opens_soon(self) -> bool:
        """Off-peak now, with an on-peak window opening within
        PRE_PEAK_BUFFER_S."""
        now = datetime.now(self.timezone)
        return not self.in_onpeak_window(now) and self.in_onpeak_window(
            now + timedelta(seconds=self.PRE_PEAK_BUFFER_S)
        )

    def odu_in_defrost(self) -> bool:
        """The outdoor unit's live draw under DEFROST_ODU_W. False without
        a live reading."""
        odu = self.hp_odu_pwr_w()
        return odu is not None and odu < self.DEFROST_ODU_W

    def charge_end_buffer_f(self) -> Optional[float]:
        """The buffer top under which a store charge ends: the base's
        buffer-empty line (the near-term RSWT, capped at MaxEwtF less 10)
        less CHARGE_END_MARGIN_F. None without a forecast."""
        if self.heating_forecast is None:
            return None
        line_f = min(round(near_term_rswt_f(self.heating_forecast), 1), self.ops.HeatingCurve.MaxEwtF - 10)
        return line_f - self.CHARGE_END_MARGIN_F

    def buffer_empty_by_margin(self) -> bool:
        """The buffer top (depth1) under charge_end_buffer_f(). False
        without the reading or a forecast."""
        line_f = self.charge_end_buffer_f()
        top_f = self.data.latest_temperatures_f.get(HCN.buffer.depth1)
        if line_f is None or top_f is None:
            return False
        if top_f < line_f:
            self.log(f"Buffer empty by the charge margin ({HCN.buffer.depth1}: {top_f} < {line_f} F)")
            return True
        return False

    # --- the tanks ----------------------------------------------------------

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
        if HCN.store_cold_pipe in temps:
            ewt_channel = HCN.store_cold_pipe
        elif HCN.hp_ewt in temps:
            ewt_channel = HCN.hp_ewt
        else:
            return False
        ewt_f = temps[ewt_channel]
        if ewt_f >= self.MAX_EWT_F:
            self.log(f"Store hot: {ewt_channel} {ewt_f} F >= {self.MAX_EWT_F} F, the heat pump can take no more")
            return True
        return False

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

    def report_cold_store(self) -> None:
        """Buffer empty, store not useful, heat pump off: one Critical
        glitch per spell. The spell ends when the store is useful again or
        the heat pump runs."""
        if self.cold_store_reported:
            return
        self.cold_store_reported = True
        self.alert(
            STORE_AND_BUFFER_COLD,
            f"Buffer top {self.buffer_top_f()} F, store top {self.store_top_f()} F, heat pump off: "
            "the house has no heat source but the boiler, which comes on only when a zone is cold. "
            "Start the heat pump.",
        )
