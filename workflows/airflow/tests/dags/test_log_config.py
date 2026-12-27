"""config/log_config.py must extend Airflow's default logging config with levels only.

Needs Airflow installed - skipped otherwise (run inside the Airflow image / CI).
"""

import importlib.util
from pathlib import Path

import pytest

pytest.importorskip("airflow")

from airflow.config_templates.airflow_local_settings import DEFAULT_LOGGING_CONFIG  # noqa: E402

LOG_CONFIG = Path(__file__).resolve().parents[2] / "config" / "log_config.py"


def _load(monkeypatch, **env):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    spec = importlib.util.spec_from_file_location("log_config_under_test", LOG_CONFIG)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.LOGGING_CONFIG


def test_extends_airflow_default_without_new_handlers(monkeypatch):
    config = _load(monkeypatch)
    assert config["handlers"] == DEFAULT_LOGGING_CONFIG["handlers"]  # Task / remote (S3) handlers untouched
    assert config["root"] == DEFAULT_LOGGING_CONFIG["root"]
    for name, logger in DEFAULT_LOGGING_CONFIG["loggers"].items():
        assert config["loggers"][name] == logger
    for name in ("include", "urllib3", "clickhouse_connect"):
        assert "handlers" not in config["loggers"][name] and config["loggers"][name]["propagate"] is True


def test_levels_come_from_environment(monkeypatch):
    config = _load(monkeypatch, DATAFLOW_LOG_LEVEL="debug", THIRD_PARTY_LOG_LEVEL="error")
    assert config["loggers"]["include"]["level"] == "DEBUG"
    assert config["loggers"]["botocore"]["level"] == "ERROR"
