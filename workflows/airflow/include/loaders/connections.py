# include/loaders/connections.py
"""
The connection registry - every connection the pipelines use, in one file:

    include/configs/_shared/connections.yml

    connections:
      sc_mysql_amtdb:                  # the conn_id configs refer to (snake_case)
        conn_type: mysql               # REQUIRED - one of SETTINGS below
        description: AMT production replica
        host: ${MYSQL_AMT_DB_HOST}     # ${VAR} / ${VAR:-default} - read from the environment (.env)
        port: ${MYSQL_AMT_DB_PORT:-3306}
        login: ${MYSQL_AMT_DB_USER}
        password: ${MYSQL_AMT_DB_PASSWORD}   # must be a ${VAR} - secrets never live in YAML
        database: ${MYSQL_AMT_DB_NAME} # handed to Airflow as `schema`, its name for the database
        read_timeout: 300              # a connector setting - required or allowed per conn_type (SETTINGS)

Settings sit beside the Airflow fields; resolve() moves them into Airflow's `extra`.
Each keeps its driver's own name and unit, so what's written is what the driver gets.

Orchestrator-agnostic: this module validates the file and resolves ${VAR}s.
include/adapters/airflow_secrets.py serves the result to Airflow as a secrets
backend, and include/loaders/config.py checks every config conn_id against it.

    python -m include.loaders.connections           # every connection, who uses it, which variables are missing
    python -m include.loaders.connections --check   # ...and connect to each database (validate_conn)
"""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from include.loaders.validation import check_keys, read_yaml

CONNECTIONS_FILE = Path(__file__).resolve().parents[1] / "configs" / "_shared" / "connections.yml"

CONN_ID = re.compile(r"[a-z][a-z0-9]*(_[a-z0-9]+)*")
# The connection fields - named for what they are; resolve() renames them to Airflow's
FIELDS = {"host", "port", "login", "password", "database"}
AIRFLOW_NAMES = {"database": "schema"}  # Airflow calls the database `schema`


@dataclass(frozen=True)
class Settings:
    fields: frozenset = frozenset()    # Required connection fields (host, port, login, password, database)
    required: frozenset = frozenset()  # Required settings
    optional: frozenset = frozenset()  # Left out → not passed to the driver at all
    timeouts: frozenset = frozenset()  # Must be whole numbers > 0 (or a ${VAR})
    flags: frozenset = frozenset()     # Must be true / false, written as is
    choices: Dict[str, frozenset] = field(default_factory=dict)  # Must be one of these


DATABASE_FIELDS = frozenset({"host", "port", "login", "password", "database"})

# What each conn_type needs - the ONLY place connection values come from: the clients
# (include/connectors/<type>/client.py) read them with ConnParams.require(), no defaults of
# their own. A conn_type missing here is rejected: add its row with the first connection of that type.
SETTINGS: Dict[str, Settings] = {
    "mysql": Settings(
        fields=DATABASE_FIELDS,
        required=frozenset({"connect_timeout",                   # s - giving up on reaching the server
                            "read_timeout",                      # s - a read waiting longer is cut off
                            "charset"}),                         # e.g. utf8mb4
        optional=frozenset({"write_timeout", "create_database"}),
        timeouts=frozenset({"connect_timeout", "read_timeout", "write_timeout"}),
        flags=frozenset({"create_database"}),                    # true: a missing database is created
    ),
    "postgres": Settings(
        fields=DATABASE_FIELDS,
        required=frozenset({"connect_timeout",                   # s - giving up on reaching the server
                            "statement_timeout",                 # ms - the server cancels longer statements
                            "sslmode"}),                         # libpq's: disable ... verify-full
        optional=frozenset({"create_database"}),
        timeouts=frozenset({"connect_timeout", "statement_timeout"}),
        flags=frozenset({"create_database"}),                    # true: a missing database is created
        choices={"sslmode": frozenset({"disable", "allow", "prefer", "require", "verify-ca", "verify-full"})},
    ),
    "clickhouse": Settings(
        fields=DATABASE_FIELDS,
        required=frozenset({"connect_timeout",                   # s - giving up on reaching the server
                            "send_receive_timeout",              # s - per query, sending and reading
                            "secure"}),                          # true = TLS (ClickHouse Cloud, port 8443)
        optional=frozenset({"verify", "ca_cert", "client_cert", "client_key", "settings", "create_database"}),
        timeouts=frozenset({"connect_timeout", "send_receive_timeout"}),
        flags=frozenset({"secure", "verify", "create_database"}),
    ),
    "http": Settings(
        fields=frozenset({"host"}),
        required=frozenset({"connect_timeout",                   # s - reaching the API
                            "read_timeout"}),                    # s - waiting for one response
        optional=frozenset({"project_keys", "tenant"}),          # Jira, CCS - include/connectors/apis/
        timeouts=frozenset({"connect_timeout", "read_timeout"}),
    ),
}

ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")  # ${VAR} or ${VAR:-default}


class ConnectionRegistryError(ValueError):
    """The registry file is malformed, or a connection's variables aren't set"""


@dataclass(frozen=True)
class ConnectionSpec:
    conn_id: str
    conn_type: str
    fields: Dict[str, Any] = field(default_factory=dict)  # host, port, login, ... as written (${VAR} unresolved)
    description: Optional[str] = None

    @property
    def variables(self) -> List[str]:
        """Every ${VAR} it reads, in order"""
        return list(dict.fromkeys(name for name, _ in _refs(self.fields)))

    def missing(self, environ: Mapping[str, str] = os.environ) -> List[str]:
        """Variables without a value and without a default"""
        return list(dict.fromkeys(name for name, default in _refs(self.fields)
                                  if default is None and not environ.get(name)))


def load_connections(path: Optional[Path] = None) -> Dict[str, ConnectionSpec]:
    """conn_id → ConnectionSpec, validated. Read on every call - the file is small, and edits apply at once."""
    path = Path(path or CONNECTIONS_FILE)
    data = read_yaml(path, ConnectionRegistryError)
    _check_keys(data, {"connections"}, {"connections"}, str(path))
    entries = data["connections"]
    if not isinstance(entries, dict) or not entries:
        raise ConnectionRegistryError(f"{path}: connections must be a non-empty mapping of conn_id → connection")

    specs, errors = {}, []
    for conn_id, entry in entries.items():
        try:
            specs[conn_id] = _build(str(conn_id), entry)
        except ConnectionRegistryError as e:
            errors.append(str(e))
    if errors:
        raise ConnectionRegistryError(f"{path}: {len(errors)} invalid connection(s):\n  - " + "\n  - ".join(errors))
    return specs


def resolve(spec: ConnectionSpec, environ: Mapping[str, str] = os.environ) -> Dict[str, Any]:
    """The connection with every ${VAR} filled in - Airflow's JSON connection format"""
    missing = spec.missing(environ)
    if missing:
        raise ConnectionRegistryError(
            f"connection {spec.conn_id!r} needs {', '.join(missing)} - set it in .env "
            f"and list it in docker-compose-airflow.base.yml (environment)"
        )
    settings = SETTINGS[spec.conn_type]
    values = _substitute(spec.fields, environ)
    empty = sorted(k for k in settings.fields | settings.required if values.get(k) in (None, ""))
    if empty:  # Possible only through a ${VAR:-} default
        raise ConnectionRegistryError(f"connection {spec.conn_id!r}: {', '.join(empty)} resolved empty - "
                                      "it's required for " + spec.conn_type)
    for key in ("port", *settings.timeouts):
        if values.get(key) not in (None, ""):
            values[key] = _whole_number(spec.conn_id, key, values[key])
    for key, allowed_values in sorted(settings.choices.items()):
        if values.get(key) not in (None, "", *allowed_values):
            raise ConnectionRegistryError(f"connection {spec.conn_id!r}: {key} must be one of "
                                          f"{sorted(allowed_values)}, got {values[key]!r}")

    # An optional setting left unset is absent - never passed to the driver (there are no client defaults)
    resolved = {"conn_type": spec.conn_type,
                **{AIRFLOW_NAMES.get(k, k): v for k, v in values.items() if k in FIELDS and v not in (None, "")}}
    extra = {k: v for k, v in values.items() if k not in FIELDS and v not in (None, "")}
    if extra:
        resolved["extra"] = extra
    return resolved


# ============================================================================
# INTERNALS
# ============================================================================

def _check_keys(data, required, allowed, where):
    check_keys(data, required, allowed, where, ConnectionRegistryError)


def _build(conn_id: str, entry: Any) -> ConnectionSpec:
    where = f"connections.{conn_id}"
    if not CONN_ID.fullmatch(conn_id):
        raise ConnectionRegistryError(f"{where}: conn_id must be snake_case (lowercase letters/digits joined by "
                                      "single underscores), e.g. postgres_reporting_service")
    if not isinstance(entry, dict) or "conn_type" not in entry:
        raise ConnectionRegistryError(f"{where}: needs conn_type, one of {sorted(SETTINGS)}")
    conn_type = entry["conn_type"]
    if conn_type not in SETTINGS:
        raise ConnectionRegistryError(f"{where}: conn_type {conn_type!r} has no SETTINGS row in "
                                      f"include/loaders/connections.py - known: {sorted(SETTINGS)}")
    settings = SETTINGS[conn_type]
    if "schema" in entry:  # A connection is a server and a login - the schema is each pipeline's
        raise ConnectionRegistryError(f"{where}: connections don't take a `schema` - use `database` for the "
                                      "database to connect to, and name the Postgres schema on each pipeline's "
                                      "source/destination")
    allowed = {"conn_type", "description"} | FIELDS | settings.required | settings.optional
    _check_keys(entry, {"conn_type"} | settings.fields | settings.required, allowed, f"{where} ({conn_type})")

    password = entry.get("password")
    if password is not None and not (isinstance(password, str) and ENV_REF.fullmatch(password)):
        raise ConnectionRegistryError(f"{where}: password must be a ${{VAR}} reference, e.g. ${{MY_DB_PASSWORD}} - "
                                      "secrets never live in YAML")
    for key in ("port", *sorted(settings.timeouts)):
        value = entry.get(key)
        if value is None or (isinstance(value, str) and ENV_REF.search(value)):
            continue  # Absent, or checked once the ${VAR} is resolved
        _whole_number(conn_id, key, value)
    for key in sorted(settings.flags & set(entry)):
        if not isinstance(entry[key], bool):  # "false" from a ${VAR} would be truthy - so no ${VAR} here
            raise ConnectionRegistryError(f"{where}: {key} must be true or false, got {entry[key]!r}")
    for key, allowed_values in sorted(settings.choices.items()):
        value = entry.get(key)
        if isinstance(value, str) and ENV_REF.search(value):
            continue  # Checked once the ${VAR} is resolved
        if key in entry and value not in allowed_values:
            raise ConnectionRegistryError(f"{where}: {key} must be one of {sorted(allowed_values)}, got {entry[key]!r}")

    fields = {k: v for k, v in entry.items() if k not in ("conn_type", "description")}
    return ConnectionSpec(conn_id, conn_type, fields, entry.get("description"))


def _whole_number(conn_id: str, key: str, value: Any) -> int:
    """Ports and timeouts: a whole number > 0 - YAML's 300 or an env var's "300", never 1.5 or true"""
    if isinstance(value, bool) or not (isinstance(value, int) or (isinstance(value, str) and value.isdigit())):
        raise ConnectionRegistryError(f"connection {conn_id!r}: {key} must be a whole number, got {value!r}")
    if int(value) <= 0:
        raise ConnectionRegistryError(f"connection {conn_id!r}: {key} must be > 0, got {value!r}")
    return int(value)


def _refs(value: Any):
    """Every (name, default) ${VAR} in a value, nested mappings and lists included - default None = required"""
    if isinstance(value, str):
        for match in ENV_REF.finditer(value):
            yield match.group(1), match.group(2)
    elif isinstance(value, dict):
        for v in value.values():
            yield from _refs(v)
    elif isinstance(value, list):
        for v in value:
            yield from _refs(v)


def _substitute(value: Any, environ: Mapping[str, str]) -> Any:
    if isinstance(value, str):
        return ENV_REF.sub(lambda m: environ.get(m.group(1)) or (m.group(2) or ""), value)
    if isinstance(value, dict):
        return {k: _substitute(v, environ) for k, v in value.items()}
    if isinstance(value, list):
        return [_substitute(v, environ) for v in value]
    return value


# ============================================================================
# python -m include.loaders.connections
# ============================================================================

def conn_params(spec: ConnectionSpec, environ: Mapping[str, str] = os.environ):
    """The resolved connection as the connectors take it - without going through Airflow"""
    from include.connectors.base import ConnParams

    resolved = resolve(spec, environ)
    return ConnParams(host=resolved.get("host"), port=resolved.get("port"), login=resolved.get("login"),
                      password=resolved.get("password"), database=resolved.get("schema"),
                      extra=resolved.get("extra", {}), conn_id=spec.conn_id)


def check(spec: ConnectionSpec, environ: Mapping[str, str] = os.environ) -> Optional[str]:
    """
    Connect for real through the connector's validate_conn - None when it works, else why not.
    Raises LookupError for a conn_type whose client has no validate_conn (nothing to check with).
    """
    import importlib

    try:
        client = importlib.import_module(f"include.connectors.{spec.conn_type}.client")
        validate = client.validate_conn
    except (ImportError, AttributeError) as e:
        raise LookupError(spec.conn_type) from e
    try:
        validate(conn_params(spec, environ))
    except Exception as e:  # The point is to report it - one bad connection never hides the rest
        return str(e)
    return None


def report(environ: Mapping[str, str] = os.environ, live: bool = False) -> str:
    """
    Every connection: type, which pipeline blocks use it, and the variables it still needs.
    live=True also connects to each database (validate_conn) - run it where the databases are reachable.
    """
    from include.loaders.config import load_pipelines  # Only for the report - config imports this module

    specs = load_connections()
    loaded = load_pipelines()
    used: Dict[str, set] = {}
    for spec in loaded.specs:
        for conn_id in (spec.source.conn_id, spec.sink.conn_id):
            used.setdefault(conn_id, set()).add(spec.pipeline)

    rows, failures = [("conn_id", "type", "status", "used by")], []
    for conn_id, spec in sorted(specs.items()):
        missing = spec.missing(environ)
        if missing:
            status = "missing " + ", ".join(missing)
        elif not live:
            status = "ok"
        else:
            try:
                problem = check(spec, environ)
            except LookupError:
                status = "ok (not checked)"
            else:
                status = "connected" if problem is None else "FAILED"
                if problem is not None:
                    failures.append(f"  {conn_id}: {problem}")
        rows.append((conn_id, spec.conn_type, status, ", ".join(sorted(used.get(conn_id, ()))) or "-"))

    widths = [max(len(r[i]) for r in rows) for i in range(3)]
    lines = [f"{a:<{widths[0]}}  {b:<{widths[1]}}  {c:<{widths[2]}}  {d}" for a, b, c, d in rows]
    if failures:
        lines += ["", "Connections that failed:"] + failures
    if loaded.errors:  # An unregistered conn_id lands here - its block doesn't load
        lines += ["", "Pipelines that failed to load (not counted above):"]
        lines += [f"  {key}: {msg}" for key, msgs in sorted(loaded.errors.items()) for msg in msgs]
    return "\n".join(lines)


if __name__ == "__main__":
    import sys

    print(report(live="--check" in sys.argv[1:]))
