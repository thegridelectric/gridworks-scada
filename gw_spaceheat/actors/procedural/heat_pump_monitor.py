from typing import TYPE_CHECKING, Optional

from gwsproto.enums import HpBossState
from gwsproto.names.hydronic_spaceheat.channel_names import (
    HydronicSpaceheatChannelNames as HCN,
)
from gwsproto.names.hydronic_spaceheat.node_names import (
    HydronicSpaceheatNodeNames as HSNN,
)
from gwsproto.names.house0.channel_names import House0ChannelNames as H0CN

if TYPE_CHECKING:
    from actors.procedural.procedural_host import ProceduralHost


class HeatPumpMonitor:
    """
    Watches whether the heat pump runs when it is called.

    The heat pump is called while hp-boss is HpOn and the hp failsafe relay
    is energized, so the call relay drives the heat pump rather than the
    buffer aquastat. It runs while its outdoor and indoor units draw more
    than HEAT_PUMP_ON_THRESHOLD_W together. A heat pump called for
    HEAT_PUMP_NOT_RUNNING_MINUTES without once being seen running has failed.
    A heat pump whose outdoor-unit power readings are missing is not known
    to be running, so it is held to the same rule.

    After a failure the heat pump is unavailable for
    HEAT_PUMP_RETRY_AFTER_HOURS, then may be called again. It stays down,
    across those retries, until it is seen running; seen running, it is
    available again at once. The host saves an outage and restores it after a
    restart (restore), so a restart neither ends it nor brings a retry forward.

    Gives a verdict and remembers it; does not actuate or change any state
    machine. Logs each change in what it sees, never the same thing twice in
    a row, each line starting with LOG_PREFIX. Every now_s is
    time.monotonic().
    """

    LOG_PREFIX = "Heat pump monitor"

    # The heat pump is running above this power, outdoor and indoor units
    # together. Standby draw stays well under it; the fleet alerter's line
    # for a running unit is 1 kW, and this sits lower to spare a unit at its
    # lowest speed.
    HEAT_PUMP_ON_THRESHOLD_W = 500
    HEAT_PUMP_NOT_RUNNING_MINUTES = 20
    HEAT_PUMP_RETRY_AFTER_HOURS = 2

    def __init__(self, *, host: "ProceduralHost"):
        self.host = host
        channels = host.layout.data_channels
        self.enabled = HCN.hp_odu_pwr in channels and H0CN.hp_failsafe_relay_state in channels
        # When the current call without the heat pump running began
        self.called_not_running_since_s: Optional[float] = None
        # True from a failure until the heat pump is seen running
        self.down = False
        self.failed_at_s: Optional[float] = None
        self.failure = ""
        # The failed_at_s whose retry has been logged
        self.logged_retry_for_s: Optional[float] = None

    def log(self, note: str) -> None:
        self.host.log(f"{self.LOG_PREFIX}: {note}")

    def parameters(self) -> str:
        return (
            f"running above {self.HEAT_PUMP_ON_THRESHOLD_W} W (odu+idu), failed after "
            f"{self.HEAT_PUMP_NOT_RUNNING_MINUTES} min called without running, "
            f"retried every {self.HEAT_PUMP_RETRY_AFTER_HOURS} h"
        )

    def is_called(self) -> bool:
        hp_boss = self.host.data.latest_machine_state.get(HSNN.hp_boss)
        return (
            hp_boss is not None
            and hp_boss.State == HpBossState.HpOn
            and self.host.data.latest_value(H0CN.hp_failsafe_relay_state) == 1
        )

    def power_is_live(self) -> bool:
        return self.host.channel_is_live(HCN.hp_odu_pwr)

    def power_w(self) -> int:
        """Outdoor and indoor units together, live readings only"""
        power_w = 0
        for channel in (HCN.hp_odu_pwr, HCN.hp_idu_pwr):
            if self.host.channel_is_live(channel):
                power_w += self.host.data.latest_value(channel) or 0
        return power_w

    def power_text(self) -> str:
        if not self.power_is_live():
            return f"{HCN.hp_odu_pwr} readings missing"
        return f"{self.power_w()} W"

    def is_running(self) -> bool:
        return self.power_is_live() and self.power_w() > self.HEAT_PUMP_ON_THRESHOLD_W

    def has_failed(self, now_s: float) -> bool:
        """Called on each pass. True when the heat pump has just failed: on
        the first failure of an outage, and again on each retry that fails."""
        if not self.enabled:
            return False
        if self.is_running():
            if self.down:
                self.log(f"heat pump running again ({self.power_text()}): it is available, the outage is over")
            elif self.called_not_running_since_s is not None:
                self.log(
                    f"heat pump running ({self.power_text()}) "
                    f"{(now_s - self.called_not_running_since_s) / 60:.1f} min after the call"
                )
            self.down = False
            self.failed_at_s = None
            self.called_not_running_since_s = None
            return False
        if not self.is_called():
            if self.called_not_running_since_s is not None:
                self.log(
                    f"call ended after {(now_s - self.called_not_running_since_s) / 60:.1f} min "
                    f"without the heat pump running ({self.power_text()})"
                )
            self.called_not_running_since_s = None
            return False
        if self.called_not_running_since_s is None:
            self.called_not_running_since_s = now_s
            self.log(
                f"heat pump called, not running yet ({self.power_text()}): it has "
                f"{self.HEAT_PUMP_NOT_RUNNING_MINUTES} min to draw more than "
                f"{self.HEAT_PUMP_ON_THRESHOLD_W} W"
            )
        if now_s - self.called_not_running_since_s < self.HEAT_PUMP_NOT_RUNNING_MINUTES * 60:
            return False
        self.failure = (
            f"was called for {self.HEAT_PUMP_NOT_RUNNING_MINUTES} minutes and never drew "
            f"more than {self.HEAT_PUMP_ON_THRESHOLD_W} W"
        )
        if not self.power_is_live():
            self.failure += f" ({HCN.hp_odu_pwr} readings are missing)"
        self.called_not_running_since_s = None
        self.down = True
        self.failed_at_s = now_s
        return True

    def restore(self, failed_at_s: float, failure: str) -> None:
        """Take up an outage from before a restart: the heat pump is down,
        and the wait until the next retry runs from failed_at_s."""
        self.down = True
        self.failed_at_s = failed_at_s
        self.failure = failure

    def unavailable(self, now_s: float) -> bool:
        """The heat pump failed lately and is not to be called"""
        if self.failed_at_s is None:
            return False
        if now_s - self.failed_at_s < self.HEAT_PUMP_RETRY_AFTER_HOURS * 3600:
            return True
        if self.logged_retry_for_s != self.failed_at_s:
            self.logged_retry_for_s = self.failed_at_s
            self.log(f"{self.HEAT_PUMP_RETRY_AFTER_HOURS} h since the heat pump failed: it may be called again")
        return False
