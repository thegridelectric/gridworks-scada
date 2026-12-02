"""The LTN's zone is the tariff's zone, read from the operational params it
loads, the same place the scada reads it; there is no LTN setting for it."""
import json
from pathlib import Path

from gwproactor_test.certs import copy_keys, uses_tls

from actors.ltn.config import LtnSettings
from ltn_app import LtnApp
from weather_source import WeatherSourceKind

CONFIG = Path(__file__).parent.parent / "config"


def test_ltn_zone_is_the_tariff_zone(tmp_path: Path) -> None:
    ops = json.loads((CONFIG / "gw.nolan.operational.params.json").read_text())
    ops["Tariff"]["TimezoneStr"] = "America/Chicago"
    ops_path = tmp_path / "operational-params.json"
    ops_path.write_text(json.dumps(ops))
    settings = LtnApp.get_settings()
    settings.paths.hardware_layout = CONFIG / "gw.nolan.layout.json"
    settings.paths.operational_params = ops_path
    settings.paths.mkdirs()
    settings.weather_source = WeatherSourceKind.Sim
    if uses_tls(settings):
        copy_keys(str(settings.paths.name), settings)
    app = LtnApp(app_settings=settings)
    app.instantiate()
    assert app.ltn.timezone.zone == "America/Chicago"
    assert app.ltn.contract_handler.timezone is app.ltn.timezone


def test_ltn_settings_have_no_timezone() -> None:
    assert "timezone_str" not in LtnSettings.model_fields
