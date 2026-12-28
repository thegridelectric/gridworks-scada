"""A deadband hold for a zone the scada calls from a room temperature."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ZoneHold:
    """The call decision for a zone held at a room temperature.

    setpoint_f:  the target room temperature.
    deadband_f:  the full width of the band around the setpoint. The call
                 closes below setpoint - deadband/2 and opens above
                 setpoint + deadband/2; inside the band it holds.
    """

    setpoint_f: float
    deadband_f: float

    @property
    def on_below_f(self) -> float:
        return self.setpoint_f - self.deadband_f / 2

    @property
    def off_above_f(self) -> float:
        return self.setpoint_f + self.deadband_f / 2

    def wanted(self, temp_f: float | None, calling: bool) -> bool:
        """The next call state. No reading holds the last state: a dead
        sensor must not flap the zone."""
        if temp_f is None:
            return calling
        if temp_f < self.on_below_f:
            return True
        if temp_f > self.off_above_f:
            return False
        return calling
