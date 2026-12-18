"""The house deficit: the heat the house is owed, in distribution kWh (see
optimal-flexibility's docs/house_thermal_mass.md).

When the supply water is below the RSWT, the zones get less than the load
and cool; the heat they did not get is a debt the house carries until a
hotter supply repays it. The derived generator keeps it up to date every
minute and publishes it on the house-deficit channel; the LTN hands the
channel's value to the FLO as its initial deficit.

- Through each hour it is the deficit the hour started with plus the heat
  missing so far: D = clip(D_start + load_est / rho - dist, 0, D_max).
- The zone temperatures can only raise it: D >= max_i (T_set - T_i) / k_i,
  with k_i the °F zone i drops per kWh of house deficit. The raise is not
  added to the missing heat, which it is another measure of: D is the
  larger of the two, and the next hour starts from it.
- It is 0 while no zone has been in heat call for at least
  RESET_HEAT_CALL_FRACTION of the last RESET_WINDOW_S, whatever the zone
  temperatures say: the thermostats are then satisfied, so the house is not
  owed heat. The missing heat is counted again from there.

The knobs are in the ops word's FloTuning Experimental: DeficitMaxKwh and
DeficitKFPerKwhList (the k_i, in the layout's zone order; a list, since the
sema codecs refuse keys that are not PascalCase, such as zone names) make
the scada track the deficit and the LTN send it to the FLO, with the
heating curve's chc regression and rho, which the FLO reads only with
DeficitEnabled; DeficitEnabled also has the FLO model the deficit and
raises the RSWT to repay it.
The scada does not read DeficitStepKwh (the FLO's deficit levels' step, in
distribution kWh, default 1.0), ComfortCostWeight (the comfort cost's
quadratic weight, default 0.1) or DeficitHoldingCostWeight (its linear
weight, default 0.1); the LTN passes them to the FLO as they are, and the
FLO uses its defaults for any left out (optimal-flexibility's
docs/house_thermal_mass.md).
"""

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional, Sequence

from gwsproto.named_types import HeatingCurve, OperationalParams

from heating_curve import rswt_f

MODULE_LOGGER = logging.getLogger(__name__)

# The reset: every zone in heat call less than this fraction of the window.
RESET_WINDOW_S = 15 * 60
RESET_HEAT_CALL_FRACTION = 0.8

# The most the deficit raises the RSWT above the load's.
RSWT_RAISE_MAX_F = 10.0

# A saved deficit older than this is not believed after a restart.
SAVED_MAX_AGE_S = 2 * 3600


@dataclass(frozen=True)
class DeficitConfig:
    """The deficit's knobs from the ops word. ``enabled`` has the FLO model
    the deficit and lets it raise the RSWT; without it the deficit is only
    tracked, published and sent in the FLO request, which ignores it
    (shadow mode)."""

    max_kwh: float
    # The k_i, in the layout's zone order.
    k_f_per_kwh: tuple[float, ...]
    enabled: bool

    @classmethod
    def from_ops(cls, ops: OperationalParams) -> Optional["DeficitConfig"]:
        """None when the tuning does not ask for the deficit (no DeficitMaxKwh
        or no DeficitKFPerKwhList); a ValueError naming the knob when one is
        malformed."""
        experimental = getattr(ops.FloTuning, "Experimental", None) or {}
        max_kwh = experimental.get("DeficitMaxKwh")
        ks = experimental.get("DeficitKFPerKwhList")
        if max_kwh is None or ks is None:
            return None
        if isinstance(max_kwh, bool) or not isinstance(max_kwh, (int, float)) or max_kwh <= 0:
            raise ValueError(f"DeficitMaxKwh must be a positive number, got {max_kwh!r}")
        if not isinstance(ks, list) or not ks:
            raise ValueError(f"DeficitKFPerKwhList must list °F per kWh in zone order, got {ks!r}")
        for i, k in enumerate(ks):
            if isinstance(k, bool) or not isinstance(k, (int, float)) or k <= 0:
                raise ValueError(f"DeficitKFPerKwhList[{i}] must be a positive number, got {k!r}")
        enabled = experimental.get("DeficitEnabled", False)
        if not isinstance(enabled, bool):
            raise ValueError(f"DeficitEnabled must be true or false, got {enabled!r}")
        return cls(
            max_kwh=float(max_kwh),
            k_f_per_kwh=tuple(float(k) for k in ks),
            enabled=enabled,
        )

    @classmethod
    def for_zones(cls, ops: OperationalParams, zone_names: Sequence[str]) -> Optional["DeficitConfig"]:
        """``from_ops``, with a ValueError also when DeficitKFPerKwhList is not
        one k per zone. The scada and the LTN both read the config here, so
        that one does not track a deficit the other hands to the FLO."""
        config = cls.from_ops(ops)
        if config is not None:
            config.k_by_zone(zone_names)
        return config

    def k_by_zone(self, zone_names: Sequence[str]) -> dict[str, float]:
        """The k_i by zone name, for the layout's zones in its order; a
        ValueError when the list is not one k per zone."""
        if len(zone_names) != len(self.k_f_per_kwh):
            raise ValueError(
                f"DeficitKFPerKwhList has {len(self.k_f_per_kwh)} entries for "
                f"{len(zone_names)} zones {list(zone_names)}"
            )
        return dict(zip(zone_names, self.k_f_per_kwh))


def rho(curve: HeatingCurve) -> float:
    """Heat pump thermal kWh per distribution kWh."""
    return curve.RhoTimes100 / 100


def carried_deficit_kwh(
    deficit_kwh: float, load_est_kwh: float, dist_kwh: float, rho: float, max_kwh: float
) -> float:
    """The deficit at the end of an hour that started at ``deficit_kwh``: what
    the house lost (``load_est_kwh``, in heat pump thermal kWh, so divided by
    rho) less what the distribution delivered, clipped to [0, max_kwh]."""
    return min(max_kwh, max(0.0, deficit_kwh + load_est_kwh / rho - dist_kwh))


def missing_heat_kwh(
    start_s: int,
    end_s: int,
    load_est_kwh_by_hour: Mapping[int, float],
    dist_wh_by_minute: Mapping[int, float],
    rho: float,
) -> float:
    """What the house lost less what the distribution delivered over the whole
    minutes of [start_s, end_s), in distribution kWh; negative when it was
    given more than it lost. The load is each hour's forecast (heat pump
    thermal kWh, by the hour's start) spread evenly over it. A minute without
    a load forecast or a distribution energy is not counted."""
    missing_kwh = 0.0
    for minute_s in range(start_s, end_s, 60):
        load_est_kwh = load_est_kwh_by_hour.get(minute_s // 3600 * 3600)
        dist_wh = dist_wh_by_minute.get(minute_s)
        if load_est_kwh is not None and dist_wh is not None:
            missing_kwh += load_est_kwh / 60 / rho - dist_wh / 1000
    return missing_kwh


def zone_floor_kwh(below_setpoint_f: Mapping[str, float], k_f_per_kwh: Mapping[str, float]) -> float:
    """The least deficit the zone temperatures say the house has: for each
    zone with a k_i, its °F below setpoint over k_i; the most of these. Zones
    above setpoint, or without a k_i, say nothing."""
    return max(
        (max(0.0, gap) / k_f_per_kwh[zone] for zone, gap in below_setpoint_f.items() if zone in k_f_per_kwh),
        default=0.0,
    )


def should_reset(zone_fractions: Mapping[str, Optional[float]]) -> bool:
    """True when every zone's heat-call fraction over the window is known and
    below RESET_HEAT_CALL_FRACTION. A zone whose fraction is unknown (no
    history covering the window) keeps the deficit."""
    return bool(zone_fractions) and all(
        f is not None and f < RESET_HEAT_CALL_FRACTION for f in zone_fractions.values()
    )


def raised_rswt_f(curve: HeatingCurve, load_kwh: float, deficit_kwh: float, setpoint_f: float) -> float:
    """The RSWT that also repays the deficit: the curve's RSWT for the load
    plus rho times the deficit (heat pump thermal kWh), never more than
    RSWT_RAISE_MAX_F above the load's own RSWT."""
    plain = rswt_f(curve, load_kwh, setpoint_f)
    raised = rswt_f(curve, load_kwh + rho(curve) * max(0.0, deficit_kwh), setpoint_f)
    return min(raised, plain + RSWT_RAISE_MAX_F)


class HeatCallHistory:
    """Each heat-call channel's changes, (ms, 0 or 1), kept for the reset
    window and one entry before it, so the share of a window a channel spent
    calling can be read."""

    def __init__(self, keep_s: int = RESET_WINDOW_S) -> None:
        self.keep_ms = keep_s * 1000
        self.changes: dict[str, list[tuple[int, int]]] = {}

    def record(self, channel: str, ms: int, value: int) -> None:
        changes = self.changes.setdefault(channel, [])
        if changes and (ms < changes[-1][0] or value == changes[-1][1]):
            return
        changes.append((ms, value))
        cutoff = ms - self.keep_ms
        # Keep the last change at or before the cutoff: it is the value the window starts with.
        while len(changes) >= 2 and changes[1][0] <= cutoff:
            changes.pop(0)

    def fraction(self, channel: str, start_ms: int, end_ms: int) -> Optional[float]:
        """The share of [start_ms, end_ms] the channel spent calling; None when
        its history does not reach back to start_ms."""
        changes = self.changes.get(channel)
        if not changes or changes[0][0] > start_ms or end_ms <= start_ms:
            return None
        calling_ms = 0
        for i, (ms, value) in enumerate(changes):
            until = changes[i + 1][0] if i + 1 < len(changes) else end_ms
            lo, hi = max(ms, start_ms), min(until, end_ms)
            if value and hi > lo:
                calling_ms += hi - lo
        return calling_ms / (end_ms - start_ms)


def save_deficit(file: Path, deficit_kwh: float, now_s: float) -> None:
    file.write_text(json.dumps({"DeficitKwh": deficit_kwh, "SavedUnixS": int(now_s)}))


def load_deficit(file: Path, now_s: float) -> Optional[float]:
    """The deficit saved by ``save_deficit``, or None when there is none, it
    cannot be read, or it is older than SAVED_MAX_AGE_S."""
    if not file.exists():
        return None
    try:
        saved = json.loads(file.read_text())
        deficit_kwh = float(saved["DeficitKwh"])
        saved_s = float(saved["SavedUnixS"])
    except (ValueError, KeyError, TypeError) as e:
        MODULE_LOGGER.warning("Ignoring %s, not a saved house deficit: %s", file, e)
        return None
    if now_s - saved_s > SAVED_MAX_AGE_S:
        return None
    return deficit_kwh
