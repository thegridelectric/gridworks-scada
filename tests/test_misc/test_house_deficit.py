"""The house deficit's arithmetic (gw_spaceheat/house_deficit.py): carried
over each hour with the heat delivered, raised by the zone temperatures,
reset once the zones are satisfied, and repaid by a capped RSWT raise."""

import json
from pathlib import Path

import pytest

from gwsproto.named_types import OperationalParams
from heating_curve import rswt_f
from house_deficit import (
    RESET_HEAT_CALL_FRACTION,
    RSWT_RAISE_MAX_F,
    SAVED_MAX_AGE_S,
    DeficitConfig,
    HeatCallHistory,
    carried_deficit_kwh,
    load_deficit,
    missing_heat_kwh,
    raised_rswt_f,
    save_deficit,
    should_reset,
    zone_floor_kwh,
)

CONFIG = Path(__file__).resolve().parents[1] / "config"


def ops(**experimental: object) -> OperationalParams:
    data = json.loads((CONFIG / "gw.house0.willow.operational.params.json").read_text())
    data["FloTuning"]["Experimental"].update(experimental)
    return OperationalParams.model_validate(data)


def test_the_deficit_grows_by_what_the_house_lost_less_what_it_was_given() -> None:
    # 6 kWh lost (heat pump thermal) at rho 1.5 is 4 distribution kWh; 3 given.
    assert carried_deficit_kwh(1.0, 6.0, 3.0, 1.5, 5.0) == pytest.approx(2.0)
    # Repaid when the house is given more than it lost, never below 0 ...
    assert carried_deficit_kwh(1.0, 6.0, 4.5, 1.5, 5.0) == pytest.approx(0.5)
    assert carried_deficit_kwh(1.0, 6.0, 9.0, 1.5, 5.0) == 0.0
    # ... nor above its max.
    assert carried_deficit_kwh(4.0, 6.0, 1.0, 1.5, 5.0) == 5.0


def test_the_missing_heat_is_counted_by_the_minute() -> None:
    hour = 1_800_000_000 // 3600 * 3600
    dist_wh = {hour + 60 * i: 50.0 for i in range(120)}
    # 6 kWh at rho 1.5 is 4 distribution kWh lost per hour, 3 given.
    assert missing_heat_kwh(hour, hour + 3600, {hour: 6.0}, dist_wh, 1.5) == pytest.approx(1.0)
    assert missing_heat_kwh(hour, hour + 1800, {hour: 6.0}, dist_wh, 1.5) == pytest.approx(0.5)
    # Each minute takes its own hour's load: the next hour lost 2, given 3.
    loads = {hour: 6.0, hour + 3600: 3.0}
    assert missing_heat_kwh(hour, hour + 7200, loads, dist_wh, 1.5) == pytest.approx(0.0)
    # A minute without a load forecast or a distribution energy is not counted.
    assert missing_heat_kwh(hour, hour + 7200, {hour: 6.0}, dist_wh, 1.5) == pytest.approx(1.0)
    del dist_wh[hour]
    assert missing_heat_kwh(hour, hour + 3600, {hour: 6.0}, dist_wh, 1.5) == pytest.approx(59 / 60)


def test_the_zones_raise_the_deficit_to_the_coldest_ones_reading() -> None:
    ks = {"main": 0.5, "up": 2.0}
    # main is 1 F below: 2 kWh; up is 2 F below: 1 kWh; the max is 2 kWh.
    assert zone_floor_kwh({"main": 1.0, "up": 2.0}, ks) == pytest.approx(2.0)
    # Above setpoint, or without a k, a zone says nothing.
    assert zone_floor_kwh({"main": -1.0, "attic": 5.0}, ks) == 0.0
    assert zone_floor_kwh({}, ks) == 0.0


def test_the_reset_needs_every_zone_known_and_below_the_threshold() -> None:
    below = RESET_HEAT_CALL_FRACTION - 0.01
    assert should_reset({"main": 0.0, "up": below})
    assert not should_reset({"main": 0.0, "up": RESET_HEAT_CALL_FRACTION})
    assert not should_reset({"main": 0.0, "up": None})
    assert not should_reset({})


def test_the_heat_call_fraction_is_time_weighted_over_the_window() -> None:
    history = HeatCallHistory(keep_s=900)
    history.record("z", 0, 1)
    history.record("z", 300_000, 1)  # no change: not kept
    history.record("z", 600_000, 0)
    history.record("z", 750_000, 1)
    assert history.changes["z"] == [(0, 1), (600_000, 0), (750_000, 1)]
    # Over [0, 900 s]: calling 0-600 and 750-900, so 750 of 900 s.
    assert history.fraction("z", 0, 900_000) == pytest.approx(750 / 900)
    # A window the history does not reach back to is unknown.
    assert history.fraction("z", -1, 900_000) is None
    assert history.fraction("other", 0, 900_000) is None


def test_the_heat_call_history_keeps_the_value_the_window_starts_with() -> None:
    history = HeatCallHistory(keep_s=900)
    history.record("z", 0, 1)
    history.record("z", 100_000, 0)
    history.record("z", 2_000_000, 1)
    # The change at 100 s is before the cutoff (1100 s) but is the value at its start.
    assert history.changes["z"] == [(100_000, 0), (2_000_000, 1)]
    assert history.fraction("z", 1_100_000, 2_000_000) == 0.0


def test_the_rswt_repays_the_deficit_by_at_most_ten_degrees() -> None:
    curve = ops().HeatingCurve
    plain = rswt_f(curve, 4.0, 68.0)
    assert raised_rswt_f(curve, 4.0, 0.0, 68.0) == plain
    small = raised_rswt_f(curve, 4.0, 0.2, 68.0)
    assert plain < small < plain + RSWT_RAISE_MAX_F
    assert raised_rswt_f(curve, 4.0, 50.0, 68.0) == plain + RSWT_RAISE_MAX_F


def test_the_config_is_read_from_the_tunings_experimental() -> None:
    assert DeficitConfig.from_ops(ops()) is None
    assert DeficitConfig.from_ops(ops(DeficitMaxKwh=4.0)) is None
    config = DeficitConfig.from_ops(ops(DeficitMaxKwh=4, DeficitKFPerKwhList=[0.5, 2]))
    assert config == DeficitConfig(max_kwh=4.0, k_f_per_kwh=(0.5, 2.0), enabled=False)
    assert config.k_by_zone(["down", "up"]) == {"down": 0.5, "up": 2.0}
    with pytest.raises(ValueError, match="DeficitKFPerKwhList"):
        config.k_by_zone(["main"])
    two = ops(DeficitMaxKwh=4, DeficitKFPerKwhList=[0.5, 2])
    assert DeficitConfig.for_zones(two, ["down", "up"]) == config
    with pytest.raises(ValueError, match="DeficitKFPerKwhList"):
        DeficitConfig.for_zones(two, ["main"])
    assert DeficitConfig.for_zones(ops(), ["main"]) is None
    enabled = DeficitConfig.from_ops(
        ops(DeficitMaxKwh=4.0, DeficitKFPerKwhList=[0.5], DeficitEnabled=True)
    )
    assert enabled is not None and enabled.enabled


@pytest.mark.parametrize(
    "experimental, named",
    [
        ({"DeficitMaxKwh": 0, "DeficitKFPerKwhList": [0.5]}, "DeficitMaxKwh"),
        ({"DeficitMaxKwh": 4.0, "DeficitKFPerKwhList": {"main": 0.5}}, "DeficitKFPerKwhList"),
        ({"DeficitMaxKwh": 4.0, "DeficitKFPerKwhList": []}, "DeficitKFPerKwhList"),
        ({"DeficitMaxKwh": 4.0, "DeficitKFPerKwhList": [-1]}, "DeficitKFPerKwhList"),
        ({"DeficitMaxKwh": 4.0, "DeficitKFPerKwhList": [0.5], "DeficitEnabled": 1}, "DeficitEnabled"),
    ],
)
def test_a_malformed_knob_is_refused_by_name(experimental: dict, named: str) -> None:
    with pytest.raises(ValueError, match=named):
        DeficitConfig.from_ops(ops(**experimental))


def test_the_deficit_survives_a_restart_but_not_a_long_one(tmp_path: Path) -> None:
    file = tmp_path / "house_deficit.json"
    assert load_deficit(file, 1000.0) is None
    save_deficit(file, 2.5, 1000.0)
    assert load_deficit(file, 1000.0 + SAVED_MAX_AGE_S) == 2.5
    assert load_deficit(file, 1001.0 + SAVED_MAX_AGE_S) is None
    file.write_text("not json")
    assert load_deficit(file, 1000.0) is None
