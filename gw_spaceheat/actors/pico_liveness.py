"""Whether a pico-fed actor's pico is still posting, and when to say it
is not. One home for the three HTTP-fed actors (tank module, BTU meter,
flow module), which each kept their own copy of this bookkeeping and
drifted: the tank module's report rate limit compared a timestamp to a
duration and its threshold was one post period, so a single slow post
read as missing and, once missing, was reported every loop tick.

A false missing report is expensive: the pico-cycler answers it by
power-cycling the shared VDC bus, so every pico on the house reboots and
rejoins wifi as a herd (the 2026-08 pico gap analysis).

Pure: every method takes the current time, so a test drives it with no
clock tricks."""

import time
from typing import Optional


class PicoLiveness:
    """A pico is missing after MISSING_MULTIPLE expected post periods of
    silence. The first missing report is due as soon as that threshold is
    crossed; while the silence lasts, one more report is due every
    REPORT_PERIOD_S; a post resets both."""

    MISSING_MULTIPLE = 2.5
    REPORT_PERIOD_S = 60

    def __init__(self, expected_post_s: float, now: Optional[float] = None) -> None:
        if expected_post_s <= 0:
            raise ValueError(f"expected_post_s must be positive, got {expected_post_s}")
        self.expected_post_s = expected_post_s
        self.last_heard = time.time() if now is None else now
        self.last_report: Optional[float] = None

    @property
    def flatline_seconds(self) -> float:
        return self.expected_post_s * self.MISSING_MULTIPLE

    def heard(self, now: float) -> None:
        self.last_heard = now
        self.last_report = None

    def missing(self, now: float) -> bool:
        return now - self.last_heard > self.flatline_seconds

    def report_due(self, now: float) -> bool:
        """True when a missing report should go out now; records it."""
        if not self.missing(now):
            return False
        if self.last_report is not None and now - self.last_report < self.REPORT_PERIOD_S:
            return False
        self.last_report = now
        return True


PICO_HEARTBEAT_PERIOD_S = 10
"""The period of the pico firmware's heartbeat post. The scada has no word
for it yet: the pico component words carry no heartbeat period, so the
firmware's constant is restated here until one does."""


class HeartbeatWatch:
    """Two log notes per silence in a pico's heartbeat: one when the heartbeat
    has been missing for MISSING_MULTIPLE periods, one when the next heartbeat
    arrives, with the length of the gap and what the pico says about itself.
    Nothing is reported or actuated; the notes are the field record of how a
    pico loses and regains its link. A pico that has never heartbeated (the
    fleet firmware before the heartbeat) is not watched."""

    MISSING_MULTIPLE = PicoLiveness.MISSING_MULTIPLE

    def __init__(self, period_s: float = PICO_HEARTBEAT_PERIOD_S) -> None:
        self.period_s = period_s
        self.last_heard: Optional[float] = None
        self.silent_since: Optional[float] = None

    @property
    def missing_seconds(self) -> float:
        return self.period_s * self.MISSING_MULTIPLE

    def heard(self, now: float, uptime_s: int, reset_cause: str) -> Optional[str]:
        """Records the heartbeat; the note when it ends a silence."""
        note = None
        if self.silent_since is not None and self.last_heard is not None:
            note = (
                f"heartbeat back after {now - self.last_heard:.0f} s of silence: "
                f"UptimeS {uptime_s}, ResetCause {reset_cause}"
            )
        self.last_heard = now
        self.silent_since = None
        return note

    def check(self, now: float) -> Optional[str]:
        """The note when the heartbeat first goes missing; None otherwise."""
        if self.last_heard is None or self.silent_since is not None:
            return None
        if now - self.last_heard <= self.missing_seconds:
            return None
        self.silent_since = now
        return (
            f"heartbeat missing for {now - self.last_heard:.0f} s "
            f"(last heard {time.strftime('%H:%M:%S', time.localtime(self.last_heard))})"
        )
