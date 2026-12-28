"""include/adapters/airflow_secrets.py - Airflow builds a Connection from the registry. Needs Airflow (the image)."""

import pytest
import yaml

pytest.importorskip("airflow")

from include.adapters.airflow_secrets import RegistrySecretsBackend  # noqa: E402


@pytest.fixture
def backend(tmp_path, monkeypatch):
    path = tmp_path / "connections.yml"
    path.write_text(yaml.safe_dump({"connections": {
        "pg_db": {"conn_type": "postgres", "host": "${T_PG_HOST}", "port": "${T_PG_PORT:-5432}",
                  "login": "${T_PG_USER}", "password": "${T_PG_PASSWORD}", "database": "reporting",
                  "statement_timeout": 300000, "connect_timeout": 30, "sslmode": "prefer"},
    }}))
    for name, value in {"T_PG_HOST": "db", "T_PG_USER": "etl", "T_PG_PASSWORD": "p@ss:/word"}.items():
        monkeypatch.setenv(name, value)
    return RegistrySecretsBackend(connections_file=str(path))


def test_registered_connection_becomes_an_airflow_connection(backend):
    conn = backend.get_connection("pg_db")
    fields = (conn.conn_type, conn.host, conn.port, conn.login, conn.schema)
    assert fields == ("postgres", "db", 5432, "etl", "reporting")
    assert conn.password == "p@ss:/word"  # JSON form - no URI escaping to get wrong
    assert conn.extra_dejson == {"statement_timeout": 300000, "connect_timeout": 30, "sslmode": "prefer"}


def test_unregistered_conn_id_falls_through(backend):
    assert backend.get_conn_value("not_here") is None
    assert backend.get_connection("not_here") is None


def test_missing_variable_raises_with_its_name(backend, monkeypatch):
    monkeypatch.delenv("T_PG_PASSWORD")
    with pytest.raises(ValueError, match="T_PG_PASSWORD"):
        backend.get_conn_value("pg_db")


def test_variables_left_to_other_backends(backend):
    assert backend.get_variable("anything") is None
