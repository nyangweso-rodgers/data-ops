"""include/loaders/connections.py: the registry validates its file and fills ${VAR}s from the environment."""

import pytest
import yaml

from include.loaders import connections
from include.loaders.connections import ConnectionRegistryError, load_connections, resolve

PG = {
    "conn_type": "postgres",
    "host": "${PG_HOST}",
    "port": "${PG_PORT:-5432}",
    "login": "${PG_USER}",
    "password": "${PG_PASSWORD}",
    "database": "${PG_DB}",
    "connect_timeout": 30,
    "statement_timeout": 300000,
    "sslmode": "${PG_SSLMODE:-prefer}",
}
HTTP_TIMEOUTS = {"connect_timeout": 10, "read_timeout": 60}  # Required on every http connection
QUOTES = {"conn_type": "http", "host": "http://api.quotable.io", **HTTP_TIMEOUTS}
SETTINGS_RESOLVED = {"connect_timeout": 30, "statement_timeout": 300000, "sslmode": "prefer"}
PG_ENV = {"PG_HOST": "db", "PG_USER": "etl", "PG_PASSWORD": "s3cret", "PG_DB": "reporting"}


@pytest.fixture
def write_registry(tmp_path):
    def write(entries) -> object:
        path = tmp_path / "connections.yml"
        path.write_text(yaml.safe_dump({"connections": entries}, sort_keys=False))
        return path
    return write


def _pg(write_registry, **changes):
    return load_connections(write_registry({"pg_db": {**PG, **changes}}))["pg_db"]


# ----------------------------------------------------------------------------
# The repo's registry
# ----------------------------------------------------------------------------

def test_repo_registry_loads_and_holds_no_secrets():
    specs = load_connections()
    assert specs and all(connections.CONN_ID.fullmatch(c) for c in specs)
    for spec in specs.values():
        password = spec.fields.get("password")
        assert password is None or connections.ENV_REF.fullmatch(password)


def test_every_repo_config_conn_id_is_registered():
    from include.loaders.config import load_pipelines

    loaded = load_pipelines()
    assert not loaded.errors
    used = {c for s in loaded.specs for c in (s.source.conn_id, s.sink.conn_id)}
    assert used <= set(load_connections())


# ----------------------------------------------------------------------------
# Resolving
# ----------------------------------------------------------------------------

def test_resolve_fills_variables_and_defaults(write_registry):
    spec = _pg(write_registry)
    assert spec.variables == ["PG_HOST", "PG_PORT", "PG_USER", "PG_PASSWORD", "PG_DB", "PG_SSLMODE"]
    assert resolve(spec, PG_ENV) == {
        "conn_type": "postgres", "host": "db", "port": 5432, "login": "etl", "password": "s3cret",
        "schema": "reporting",  # database → Airflow's `schema`
        "extra": SETTINGS_RESOLVED,  # Settings → extra
    }


def test_resolve_prefers_the_environment_over_the_default(write_registry):
    resolved = resolve(_pg(write_registry), {**PG_ENV, "PG_PORT": "6543", "PG_SSLMODE": "require"})
    assert (resolved["port"], resolved["extra"]["sslmode"]) == (6543, "require")


def test_missing_variables_named_without_values(write_registry):
    spec = _pg(write_registry)
    env = {"PG_HOST": "db", "PG_DB": "reporting"}
    assert spec.missing(env) == ["PG_USER", "PG_PASSWORD"]  # Defaulted ones are never missing
    with pytest.raises(ConnectionRegistryError, match="'pg_db' needs PG_USER, PG_PASSWORD - set it in .env"):
        resolve(spec, env)


def test_empty_variable_counts_as_missing(write_registry):
    assert _pg(write_registry).missing({**PG_ENV, "PG_PASSWORD": ""}) == ["PG_PASSWORD"]


@pytest.mark.parametrize("env, message", [
    ({"PG_PORT": "abc"}, "port must be a whole number, got 'abc'"),
    ({"PG_TIMEOUT": "1.5"}, "statement_timeout must be a whole number, got '1.5'"),
    ({"PG_TIMEOUT": "0"}, "statement_timeout must be > 0"),
])
def test_numbers_checked_once_resolved(write_registry, env, message):
    spec = _pg(write_registry, statement_timeout="${PG_TIMEOUT:-300000}")
    assert resolve(spec, PG_ENV)["extra"]["statement_timeout"] == 300000  # "300000" from the default → int
    with pytest.raises(ConnectionRegistryError, match=message):
        resolve(spec, {**PG_ENV, **env})


@pytest.mark.parametrize("key", ["statement_timeout", "host"])  # A setting or a field
def test_required_value_resolving_empty_rejected(write_registry, key):
    spec = _pg(write_registry, **{key: "${PG_EMPTY:-}"})
    with pytest.raises(ConnectionRegistryError, match=f"{key} resolved empty - it's required for postgres"):
        resolve(spec, PG_ENV)


def test_optional_setting_resolving_empty_is_left_out(write_registry):
    entry = {"conn_type": "clickhouse", "host": "ch", "port": 8443, "login": "etl", "password": "${CH_PASSWORD}",
             "database": "default", "connect_timeout": 30, "send_receive_timeout": 300, "secure": True,
             "ca_cert": "${CH_CA_CERT:-}"}
    spec = load_connections(write_registry({"ch_db": entry}))["ch_db"]
    assert "ca_cert" not in resolve(spec, {"CH_PASSWORD": "x"})["extra"]  # Not passed to the driver at all


def test_choices_checked_once_resolved(write_registry):
    with pytest.raises(ConnectionRegistryError, match="sslmode must be one of .*got 'on'"):
        resolve(_pg(write_registry), {**PG_ENV, "PG_SSLMODE": "on"})


def test_literal_values_pass_through(write_registry):
    path = write_registry({"quotes_api": QUOTES})
    assert resolve(load_connections(path)["quotes_api"], {}) == {
        "conn_type": "http", "host": "http://api.quotable.io", "extra": HTTP_TIMEOUTS}


# ----------------------------------------------------------------------------
# Validation
# ----------------------------------------------------------------------------

PG_MIN = {"conn_type": "postgres", "host": "db", "port": 5432, "login": "etl", "password": "${PG_PASSWORD}",
          "database": "reporting", "connect_timeout": 30, "statement_timeout": 300000, "sslmode": "prefer"}
MY_MIN = {"conn_type": "mysql", "host": "db", "port": 3306, "login": "etl", "password": "${MY_PASSWORD}",
          "database": "amt", "connect_timeout": 30, "read_timeout": 300, "charset": "utf8mb4"}


def _without(entry, key):
    return {k: v for k, v in entry.items() if k != key}


@pytest.mark.parametrize("conn_id, entry, message", [
    ("Bad-Id", PG_MIN, "conn_id must be snake_case"),
    ("pg", {"host": "x"}, "needs conn_type"),
    ("pg", {"conn_type": "generic"}, "conn_type 'generic' has no SETTINGS row"),
    ("pg", {"conn_type": "postgres"}, "statement_timeout"),  # Required per type
    ("my", {"conn_type": "mysql"}, "read_timeout"),
    ("ch", {"conn_type": "clickhouse"}, "send_receive_timeout"),
    ("pg", {**PG_MIN, "pasword": "${X}"}, "pasword"),
    ("pg", {**PG_MIN, "read_timeout": 300}, "read_timeout"),  # A mysql setting, not a postgres one
    ("pg", {**PG_MIN, "extra": {"sslmode": "require"}}, "extra"),  # Settings are flat - no extra block
    ("pg", _without(PG_MIN, "connect_timeout"), "connect_timeout"),  # No client default to fall back on
    ("pg", _without(PG_MIN, "sslmode"), "sslmode"),
    ("pg", _without(PG_MIN, "port"), "port"),  # Fields too
    ("pg", _without(PG_MIN, "database"), "database"),
    ("pg", {**PG_MIN, "sslmode": "on"}, "sslmode must be one of"),
    ("my", _without(MY_MIN, "charset"), "charset"),
    ("my", {**MY_MIN, "schema": "x"}, "connections don't take a `schema`"),
    ("pg", {**PG_MIN, "schema": "public"}, "name the Postgres schema on each pipeline"),  # Per pipeline, not here
    ("pg", {**PG_MIN, "password": "hunter2"}, "password must be a \\$\\{VAR\\}"),
    ("pg", {**PG_MIN, "password": "pre-${X}"}, "password must be a \\$\\{VAR\\}"),
    ("pg", {**PG_MIN, "port": "5432a"}, "port must be a whole number"),
    ("pg", {**PG_MIN, "statement_timeout": 1.5}, "statement_timeout must be a whole number"),
    ("pg", {**PG_MIN, "statement_timeout": True}, "statement_timeout must be a whole number"),
    ("pg", {**PG_MIN, "statement_timeout": 0}, "statement_timeout must be > 0"),
    ("pg", {**PG_MIN, "create_database": "false"}, "create_database must be true or false"),
    ("pg", {**PG_MIN, "create_database": "${CREATE_DB}"}, "create_database must be true or false"),
    ("api", {**QUOTES, "create_database": True}, "create_database"),  # Databases only
    ("api", {"conn_type": "http"}, "host"),
    ("api", {"conn_type": "http", "host": "http://x", "connect_timeout": 10}, "read_timeout"),  # No HTTP default
])
def test_invalid_entry_rejected(write_registry, conn_id, entry, message):
    with pytest.raises(ConnectionRegistryError, match=message):
        load_connections(write_registry({conn_id: entry}))


def test_every_invalid_entry_reported_at_once(write_registry):
    path = write_registry({
        "a_db": {**PG_MIN, "password": "x"},
        "b_db": {},
        "c_db": QUOTES,
    })
    with pytest.raises(ConnectionRegistryError, match="2 invalid connection") as e:
        load_connections(path)
    assert "connections.a_db" in str(e.value) and "connections.b_db" in str(e.value)


@pytest.mark.parametrize("text, message", [
    ("{}", "connections"),
    ("connections: {}", "non-empty mapping"),
    ("connections: [a]", "non-empty mapping"),
    ("connections:\n  a_db: {conn_type: http}\n  a_db: {conn_type: http}\n", "duplicate key 'a_db'"),
])
def test_malformed_file_rejected(tmp_path, text, message):
    path = tmp_path / "connections.yml"
    path.write_text(text)
    with pytest.raises(ConnectionRegistryError, match=message):
        load_connections(path)


# ----------------------------------------------------------------------------
# The report (python -m include.loaders.connections)
# ----------------------------------------------------------------------------

def test_report_shows_status_and_users_never_values(monkeypatch):
    env = {"SC_REPORTING_SERVICE_PG_DB_PASSWORD": "never-printed"}
    out = connections.report(env)
    lines = {line.split()[0]: line for line in out.splitlines()[1:] if line.strip()}
    assert "missing" in lines["sc_postgres_reporting_service"]
    assert "etl_amtdb_to_postgres" in lines["sc_postgres_reporting_service"]
    assert "ok" in lines["quotes_api"].split()
    assert "never-printed" not in out


def test_create_database_reaches_the_connector(write_registry):
    spec = _pg(write_registry, create_database=False)
    assert resolve(spec, PG_ENV)["extra"]["create_database"] is False  # False is kept, not dropped as empty


# ----------------------------------------------------------------------------
# The live check (make connections → --check)
# ----------------------------------------------------------------------------

def test_conn_params_without_airflow(write_registry):
    params = connections.conn_params(_pg(write_registry), PG_ENV)
    assert (params.host, params.port, params.login, params.database) == ("db", 5432, "etl", "reporting")
    assert params.extra == SETTINGS_RESOLVED
    assert params.conn_id == "pg_db"  # So a missing value is reported against its connection


def test_check_uses_the_connectors_validate_conn(write_registry, monkeypatch):
    from include.connectors.base import ConnectorError
    from include.connectors.postgres import client

    seen = []
    monkeypatch.setattr(client, "validate_conn", lambda params: seen.append(params.host))
    assert connections.check(_pg(write_registry), PG_ENV) is None and seen == ["db"]

    def refuse(params):
        raise ConnectorError("Postgres: login 'etl' refused on db:5432")

    monkeypatch.setattr(client, "validate_conn", refuse)
    assert connections.check(_pg(write_registry), PG_ENV) == "Postgres: login 'etl' refused on db:5432"


def test_check_skips_types_without_validate_conn(write_registry):
    path = write_registry({"quotes_api": QUOTES})
    with pytest.raises(LookupError):
        connections.check(load_connections(path)["quotes_api"], {})
