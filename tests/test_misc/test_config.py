"""Test config module"""
import os
import textwrap
from pathlib import Path
import logging

import dotenv
import pytest
from gwproactor.config import Paths
from clock import ClockSource
from plant_link import PlantLinkKind
from weather_source import WeatherSourceKind
from gwproactor.config.mqtt import TLSInfo
from gwproactor import ProactorSettings

from actors.config import AdminLinkSettings
from actors.config import PersisterSettings
from actors.config import ScadaPaths
from gwproactor.config import LoggingSettings
from gwproactor.config import MQTTClient
from actors.config import ScadaSettings
from gwproactor_test.clean import DefaultTestEnv


@pytest.fixture
def clean_scada_env(monkeypatch):
    for env_var in list(os.environ):
        if env_var.startswith("SCADA_"):
            monkeypatch.delenv(env_var, raising=False)


@pytest.mark.parametrize(
    "default_test_env",
    [DefaultTestEnv(use_test_dotenv=False)],
    indirect=True,
)
def test_scada_settings_defaults(default_test_env, clean_test_env, clean_scada_env):
    """Test ScadaSettings defaults"""

    # defaults
    settings = ScadaSettings()
    exp_local_mqtt = MQTTClient(
        tls=TLSInfo(
            use_tls=False
        ).update_tls_paths(
            Paths().certs_dir,
            "local_mqtt"
        )
    )
    exp = dict(
        pico_cycler_state_logging=False,
        unknown_channel_logging=False,
        power_meter_logging_level=logging.WARNING,
        local_mqtt=exp_local_mqtt.model_dump(),
        gridworks_mqtt=MQTTClient(
            tls=TLSInfo(use_tls=False).update_tls_paths(
                Paths().certs_dir,
                "gridworks_mqtt"
            )
        ).model_dump(),
        proactor=ProactorSettings().model_dump(),
        paho_logging=False,
        clock_source=ClockSource.Wall,
        plant_link=PlantLinkKind.Broker,
        weather_source=WeatherSourceKind.Gwwf,
        weather_api_url="https://forecast.electricity.works/hw1-isone-weather",
        weather_pull_timeout_s=20,
        seconds_per_report=300,
        seconds_per_snapshot=30,
        async_power_reporting_threshold=0.02,
        power_meter_lost_after_s=10,
        paths=ScadaPaths().model_dump(),
        logging=LoggingSettings().model_dump(),
        persister=PersisterSettings().model_dump(),
        admin=AdminLinkSettings(
            tls=TLSInfo(use_tls=False).update_tls_paths(
                Paths().certs_dir,
                "admin"
            )
        ).model_dump(),
        contract_rep_logging_level=20,
        garage_setpoint_f=None,
        living_rm_authorized_setpoint_f=None,
        living_rm_band_f=0.08,
        living_rm_adder_f=2.0,
        living_rm_floor_step_f=0.15,
        living_rm_fancoil_cutin_f=0.4,
    )
    assert settings.local_mqtt.tls.model_dump() == exp_local_mqtt.tls.model_dump()
    assert settings.local_mqtt.model_dump() == exp_local_mqtt.model_dump()
    assert settings.model_dump() == exp
    assert settings.local_mqtt == exp_local_mqtt
    assert settings.local_mqtt.username is None
    assert settings.local_mqtt.password.get_secret_value() == ""


@pytest.mark.parametrize(
    "default_test_env",
    [DefaultTestEnv(use_test_dotenv=False)],
    indirect=True,
)
def test_scada_settings_from_env(
    default_test_env, monkeypatch, clean_test_env, clean_scada_env
):
    """Verify settings loaded from env as expected. """
    settings = ScadaSettings()
    assert settings.seconds_per_report == 300
    assert settings.local_mqtt.host == "localhost"
    assert settings.local_mqtt.password.get_secret_value() == ""
    assert settings.gridworks_mqtt.host == "localhost"
    assert settings.gridworks_mqtt.password.get_secret_value() == ""
    exp = dict(
        SCADA_SECONDS_PER_REPORT="1",
        SCADA_LOCAL_MQTT__HOST="foo",
        SCADA_LOCAL_MQTT__PASSWORD="a",
        SCADA_GRIDWORKS_MQTT__HOST="b",
        SCADA_GRIDWORKS_MQTT__PASSWORD="c",
    )
    for k, v in exp.items():
        monkeypatch.setenv(k, v)
    settings = ScadaSettings()
    assert settings.seconds_per_report == int(exp["SCADA_SECONDS_PER_REPORT"])
    assert settings.local_mqtt.host == exp["SCADA_LOCAL_MQTT__HOST"]
    assert settings.local_mqtt.password.get_secret_value() == exp["SCADA_LOCAL_MQTT__PASSWORD"]
    assert settings.gridworks_mqtt.host == exp["SCADA_GRIDWORKS_MQTT__HOST"]
    assert settings.gridworks_mqtt.password.get_secret_value() == exp["SCADA_GRIDWORKS_MQTT__PASSWORD"]


@pytest.mark.parametrize(
    "default_test_env",
    [DefaultTestEnv(use_test_dotenv=False)],
    indirect=True,
)
def test_scada_settings_from_dotenv(
    default_test_env, monkeypatch, tmp_path, clean_test_env, clean_scada_env
):
    """Verify settings loaded from .env file as expected. """
    env_file = Path(tmp_path) / ".env"
    settings = ScadaSettings(_env_file=env_file)
    assert settings.seconds_per_report == 300
    assert settings.local_mqtt.host == "localhost"
    assert settings.local_mqtt.password.get_secret_value() == ""
    seconds_per_report = 1
    host = "x"
    password = "y"
    with env_file.open("w") as f:
        f.write(
            textwrap.dedent(
                f"""
                SCADA_SECONDS_PER_REPORT={seconds_per_report}
                SCADA_LOCAL_MQTT__HOST={host}
                SCADA_LOCAL_MQTT__PASSWORD={password}
                """
            )
        )
    working_dir = tmp_path / "foo/bar"
    working_dir.mkdir(parents=True)
    monkeypatch.chdir(working_dir)
    settings = ScadaSettings(_env_file=dotenv.find_dotenv(str(env_file)))
    assert settings.seconds_per_report == seconds_per_report
    assert settings.local_mqtt.host == host
    assert settings.local_mqtt.password.get_secret_value() == password


def test_scada_settings_from_env_and_dotenv(monkeypatch, tmp_path, clean_test_env):
    """Verify settings loaded from both environment variables and .env and as expected - environment variables
    take precedence"""
    env = dict(
        SCADA_LOCAL_MQTT__PASSWORD="1"
    )
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    dotenv_ = dict(
        SCADA_GRIDWORKS_MQTT__PASSWORD="2"
    )
    env_file = Path(tmp_path) / ".env"
    with env_file.open("w") as f:
        for k, v in dotenv_.items():
            f.write(f"{k}={v}\n")
    settings = ScadaSettings(_env_file=env_file)
    assert settings.local_mqtt.password.get_secret_value() == env["SCADA_LOCAL_MQTT__PASSWORD"]
    assert settings.gridworks_mqtt.password.get_secret_value() == dotenv_["SCADA_GRIDWORKS_MQTT__PASSWORD"]
