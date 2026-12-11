"""residential.tou.tariff and gregorian.holiday: the Versant A-1 instance
conforms, and each axiom clause refuses one mutation of it."""
import copy
import json
from pathlib import Path

from gwsproto.named_types import GregorianHoliday, ResidentialTouTariff
from tests.named_types.sema_oracle import assert_conforms, assert_refused

CONFIG = Path(__file__).parent.parent / "config"


def versant() -> dict:
    return copy.deepcopy(
        json.loads((CONFIG / "gw.nolan.operational.params.json").read_text())["Tariff"]
    )


def schedule(d: dict, period: str) -> dict:
    return next(p for p in d["Periods"] if p["Period"] == period)


def test_versant_a1_conforms() -> None:
    assert_conforms(ResidentialTouTariff.model_validate(versant()))


def test_residential_tou_tariff_axiom_1_shoulder_overlaps_onpeak() -> None:
    d = versant()
    schedule(d, "Shoulder")["Windows"][0]["Start"] = "11:00"
    assert_refused(ResidentialTouTariff, d, match="Axiom 1 \\(PerDayWindowNonOverlap\\)")


def test_residential_tou_tariff_axiom_2_offpeak_with_a_window() -> None:
    d = versant()
    schedule(d, "OffPeak")["Windows"] = [
        {"Start": "20:00", "End": "23:00", "Days": ["Monday"], "TypeName": "gw.tou.window", "Version": "000"}
    ]
    assert_refused(ResidentialTouTariff, d, match="Axiom 2 \\(OffPeakHasNoWindows\\)")


def test_residential_tou_tariff_axiom_3_two_shoulder_entries() -> None:
    d = versant()
    d["Periods"].append(
        {"Period": "Shoulder", "UtilityLabel": "Mid", "Windows": [], "TypeName": "tou.period.schedule", "Version": "000"}
    )
    assert_refused(ResidentialTouTariff, d, match="Axiom 3 \\(OnePeriodPerRung\\)")


def test_residential_tou_tariff_axiom_4_a_gap_between_seasons() -> None:
    d = versant()
    d["Seasons"][1]["Start"] = "03-02"
    assert_refused(ResidentialTouTariff, d, match="Axiom 4 \\(SeasonsCoverTheYear\\)")


def test_residential_tou_tariff_axiom_4_b_overlapping_seasons() -> None:
    d = versant()
    d["Seasons"][1]["Start"] = "02-28"
    assert_refused(ResidentialTouTariff, d, match="Axiom 4 \\(SeasonsCoverTheYear\\)")


def test_residential_tou_tariff_axiom_5_a_missing_price() -> None:
    d = versant()
    d["DeliveryPrices"].pop()
    assert_refused(ResidentialTouTariff, d, match="Axiom 5 \\(PricesComplete\\)")


def test_residential_tou_tariff_axiom_5_b_price_for_an_unknown_season() -> None:
    d = versant()
    d["DeliveryPrices"].append(dict(d["DeliveryPrices"][0], Season="Spring"))
    assert_refused(ResidentialTouTariff, d, match="Axiom 5 \\(PricesComplete\\)")


def test_residential_tou_tariff_axiom_6_two_holidays_on_one_date() -> None:
    d = versant()
    d["Holidays"].append(
        {"Name": "Boxing Eve", "MonthDay": "12-25", "TypeName": "gregorian.holiday", "Version": "000"}
    )
    assert_refused(ResidentialTouTariff, d, match="Axiom 6 \\(NoDuplicateHolidays\\)")


def test_residential_tou_tariff_axiom_7_alias_names_another_utility() -> None:
    d = versant()
    d["Alias"] = "cmp.a1.home.eco.bonus"
    assert_refused(ResidentialTouTariff, d, match="Axiom 7 \\(AliasNamesTheUtility\\)")


def test_gregorian_holiday_axiom_1_a_both_forms() -> None:
    d = {"Name": "X", "MonthDay": "01-01", "Month": 1, "Weekday": "Monday", "Ordinal": 1,
         "TypeName": "gregorian.holiday", "Version": "000"}
    assert_refused(GregorianHoliday, d, match="Axiom 1 \\(OneRuleForm\\)")


def test_gregorian_holiday_axiom_1_b_partial_triple() -> None:
    d = {"Name": "X", "Month": 1, "Weekday": "Monday", "TypeName": "gregorian.holiday", "Version": "000"}
    assert_refused(GregorianHoliday, d, match="Axiom 1 \\(OneRuleForm\\)")
