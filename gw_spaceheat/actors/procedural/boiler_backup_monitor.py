# actors/procedural/boiler_backup_monitor.py

from typing import TYPE_CHECKING, Optional

from gwsproto.names.hydronic_spaceheat.channel_names import (
    HydronicSpaceheatChannelNames as HCN,
)

if TYPE_CHECKING:
    from actors.procedural.procedural_host import ProceduralHost


class BoilerBackupMonitor:
    """
    Diagnostic monitor for the boiler backup: is the boiler firing while the
    house relies on it?

    Judges on boiler power alone. The boiler runs on its own aquastat, whose
    setting the scada does not know, so buffer temperatures say nothing about
    whether it should be firing.

    A proper run is OIL_BOILER_MIN_RUN_MINUTES of unbroken firing, so a boiler
    that tries to start and gives up never passes. Once the watch starts:
      - until the first proper run, the backup has failed if there is none
        within OIL_BOILER_FIRST_RUN_DEADLINE_MINUTES
      - after it, the backup has failed if OIL_BOILER_MAX_MINUTES_BETWEEN_RUNS
        go by without one: a boiler that has shown it works may rest on its
        aquastat

    A boiler whose power readings are missing is not known to be firing, so it
    is held to the same deadlines.

    Gives a verdict and remembers it; does not actuate or change any state
    machine. Every now_s is time.monotonic().
    """

    # The boiler is firing above this power. Its idle draw goes up to about
    # 30 W (beech); hours of steady firing average 130 W (elm) to 320 W (beech).
    OIL_BOILER_ON_THRESHOLD_W = 60
    # Unbroken firing that counts as a proper run
    OIL_BOILER_MIN_RUN_MINUTES = 3
    # How long the boiler has to complete its first proper run
    OIL_BOILER_FIRST_RUN_DEADLINE_MINUTES = 10
    # How long after its last proper run a boiler that has worked has failed
    OIL_BOILER_MAX_MINUTES_BETWEEN_RUNS = 60
    # How long a failed backup is left alone before it may be tried again
    OIL_BOILER_RETRY_AFTER_HOURS = 24

    def __init__(self, *, host: "ProceduralHost"):
        self.host = host
        self.enabled = HCN.oil_boiler_pwr in host.layout.data_channels

        self.firing_since_s: Optional[float] = None
        self.watch_started_s: Optional[float] = None
        # The latest moment a proper run was under way, since the watch started
        self.last_proper_run_s: Optional[float] = None
        self.failed_at_s: Optional[float] = None
        self.failure = ""

    # ------------------------------------------------------------
    # Boiler power, as the scada forwards it
    # ------------------------------------------------------------

    def process_power(self, power_w: int, now_s: float) -> None:
        if power_w > self.OIL_BOILER_ON_THRESHOLD_W:
            if self.firing_since_s is None:
                self.firing_since_s = now_s
            return
        self._note_proper_run(now_s)
        self.firing_since_s = None

    # ------------------------------------------------------------
    # Verdict
    # ------------------------------------------------------------

    def start_watch(self, now_s: float) -> None:
        """The house relies on the boiler from now on: the boiler has yet to
        show that it works."""
        self.watch_started_s = now_s
        self.last_proper_run_s = None

    def has_failed(self, now_s: float) -> bool:
        """True if the backup has failed. Call while the house relies on the
        boiler and is cold."""
        if not self.enabled or self.watch_started_s is None:
            return False

        power_is_live = self.host.channel_is_live(HCN.oil_boiler_pwr)
        if not power_is_live:
            self.firing_since_s = None
        self._note_proper_run(now_s)

        if self.last_proper_run_s is None:
            if now_s - self.watch_started_s < self.OIL_BOILER_FIRST_RUN_DEADLINE_MINUTES * 60:
                return False
            self.failure = (
                f"was not seen firing for {self.OIL_BOILER_MIN_RUN_MINUTES} minutes without "
                f"interruption in its first {self.OIL_BOILER_FIRST_RUN_DEADLINE_MINUTES} minutes"
            )
        else:
            if now_s - self.last_proper_run_s < self.OIL_BOILER_MAX_MINUTES_BETWEEN_RUNS * 60:
                return False
            self.failure = (
                f"worked at first, then was not seen firing for {self.OIL_BOILER_MIN_RUN_MINUTES} "
                "minutes without interruption in the last "
                f"{self.OIL_BOILER_MAX_MINUTES_BETWEEN_RUNS} minutes"
            )
        if not power_is_live:
            self.failure += f" ({HCN.oil_boiler_pwr} readings are missing)"
        self.failed_at_s = now_s
        return True

    def backup_failed(self, now_s: float) -> bool:
        """True for OIL_BOILER_RETRY_AFTER_HOURS after a failure. Kept in memory only:
        a restart also gives the boiler another try."""
        return (
            self.failed_at_s is not None
            and now_s - self.failed_at_s < self.OIL_BOILER_RETRY_AFTER_HOURS * 3600
        )

    # ------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------

    def _note_proper_run(self, now_s: float) -> None:
        if (
            self.firing_since_s is not None
            and now_s - self.firing_since_s >= self.OIL_BOILER_MIN_RUN_MINUTES * 60
        ):
            self.last_proper_run_s = now_s
