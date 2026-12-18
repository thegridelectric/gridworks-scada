"""The LTN hands the FLO the scada's house-deficit channel as it is, and adds
the deficit's change over the slot under way back to its load history
(house_deficit.py)."""

import pytest

from actors.ltn.ltn import Ltn
from gwsproto.names.hydronic_spaceheat.channel_names import HydronicSpaceheatChannelNames as HCN
from house_deficit import DeficitConfig, carried_deficit_kwh
from tests.actors.test_ltn_rswt import FORECAST_START_S, ltn_at

SLOT_S = FORECAST_START_S + 3600


def deficit_ltn(monkeypatch: pytest.MonkeyPatch, enabled: bool = True) -> Ltn:
    ltn = ltn_at(monkeypatch, SLOT_S - 300)
    ltn.deficit_config = DeficitConfig(max_kwh=4.0, k_f_per_kwh=(0.5,), enabled=enabled)
    ltn._deficit_last_ask = None
    ltn.latest_channel_values = {HCN.house_deficit: 1000, HCN.last_hour_dist_energy: 3000}
    return ltn


def test_without_the_config_or_the_channel_there_is_no_deficit(monkeypatch: pytest.MonkeyPatch) -> None:
    ltn = deficit_ltn(monkeypatch)
    ltn.deficit_config = None
    assert ltn.house_deficit_kwh() is None
    ltn = deficit_ltn(monkeypatch)
    del ltn.latest_channel_values[HCN.house_deficit]
    assert ltn.house_deficit_kwh() is None


def test_the_deficit_is_the_scadas_as_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever the last request's forecast says was missing: a scada that
    reset the deficit has satisfied zones."""
    ltn = deficit_ltn(monkeypatch)
    ltn._deficit_last_ask = (SLOT_S - 3600, 6.0, 1.0)
    assert ltn.house_deficit_kwh() == 1.0
    ltn.latest_channel_values[HCN.house_deficit] = 0
    assert ltn.house_deficit_kwh() == 0.0


def test_the_carry_is_the_deficits_change_over_the_slot_under_way(monkeypatch: pytest.MonkeyPatch) -> None:
    ltn = deficit_ltn(monkeypatch)
    assert ltn.deficit_carry_kwh(SLOT_S) == 0.0
    # A request for another slot is not the slot under way's.
    ltn._deficit_last_ask = (SLOT_S - 7200, 6.0, 1.0)
    assert ltn.deficit_carry_kwh(SLOT_S) == 0.0
    ltn._deficit_last_ask = (SLOT_S - 3600, 6.0, 1.0)
    rho = ltn.ops.HeatingCurve.RhoTimes100 / 100
    expected = carried_deficit_kwh(1.0, 6.0, 3.0, rho, 4.0) - 1.0
    assert expected > 0
    assert ltn.deficit_carry_kwh(SLOT_S) == pytest.approx(expected)
    # The scada's deficit is 0 while the zones are satisfied: nothing to add back.
    ltn.latest_channel_values[HCN.house_deficit] = 0
    assert ltn.deficit_carry_kwh(SLOT_S) == 0.0


@pytest.mark.parametrize("enabled", [False, True])
def test_the_load_history_adds_back_the_carry_only_when_enabled(
    monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    ltn = deficit_ltn(monkeypatch, enabled=enabled)
    ltn.update_load_history(SLOT_S, deficit_carry_kwh=1.5)
    assert ltn.load_history.dist_kwh[-1] == (SLOT_S - 3600, 4.5 if enabled else 3.0)


def test_the_next_hours_load_is_filed_for_the_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    ltn = deficit_ltn(monkeypatch)
    load = ltn.first_hour_load_kwh()
    assert load is not None and load > 0
