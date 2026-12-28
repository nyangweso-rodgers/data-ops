# include/connectors/clickhouse/client.py
"""
ClickHouse connectivity (clickhouse-connect, HTTP interface) and identifier quoting.

Connection: host, port (8123, or 8443 for TLS), login, password, database (Airflow's `schema`),
plus the registry's clickhouse settings (include/loaders/connections.py): required secure,
connect_timeout, send_receive_timeout; optional verify, ca_cert, client_cert, client_key, settings.

Same function names as the other database clients (mysql/, postgres/):
    get_conn_config(conn)              the driver's connect arguments - pure, no connection
    connect(conn) / connection(conn)   a client / one that's closed after the `with` block
    create_database(conn, name)        if it doesn't exist - only on connections with create_database: true
"""

from contextlib import contextmanager
from typing import Any, Dict, Iterator, Optional

from include.connectors.base import ConnectorValidationError, ConnParams


def get_conn_config(conn: ConnParams, database: Optional[str] = None) -> Dict[str, Any]:
    """
    clickhouse_connect.get_client arguments - every value from the connection (connections.yml),
    none defaulted here: a missing one raises. Optional TLS settings are passed only when set.
    """
    config = {
        "host": conn.require("host"),
        "port": conn.require("port"),
        "username": conn.require("login"),
        "password": conn.require("password"),
        "database": database or conn.require("database"),
        "secure": as_bool(conn.require("secure")),
        "connect_timeout": int(conn.require("connect_timeout")),  # Seconds
        "send_receive_timeout": int(conn.require("send_receive_timeout")),
        "client_name": conn.label(),  # Sent as the User-Agent - system.query_log.http_user_agent
    }
    for key in ("verify", "ca_cert", "client_cert", "client_key"):
        if key in conn.extra:
            config[key] = as_bool(conn.extra[key]) if key == "verify" else conn.extra[key]
    if conn.extra.get("settings"):
        config["settings"] = dict(conn.extra["settings"])
    return config


def connect(conn: ConnParams, database: Optional[str] = None):
    import clickhouse_connect  # Lazy: only tasks that use ClickHouse need the driver

    return clickhouse_connect.get_client(**get_conn_config(conn, database))


@contextmanager
def connection(conn: ConnParams, database: Optional[str] = None) -> Iterator[Any]:
    client = connect(conn, database)
    try:
        yield client
    finally:
        client.close()


def create_database(conn: ConnParams, name: str) -> bool:
    """
    Create the database if it's missing - True if it was created. Only on a connection with
    create_database: true; elsewhere a missing database is an error, so a typo in a config's
    `database` fails the run instead of quietly filling a new database nobody reads.
    Checked first: CREATE DATABASE IF NOT EXISTS needs the CREATE grant even when it exists.
    Runs in the connection's own `database` (connections.yml) - the target may not exist yet.
    """
    with connection(conn) as client:
        if int(client.command(f"EXISTS DATABASE {quote_ident(name)}")):
            return False
        if not conn.extra.get("create_database"):
            raise ConnectorValidationError(
                f"ClickHouse: database {name!r} doesn't exist on {conn.host} - create it, or "
                "set create_database: true on the connection (test databases only)")
        client.command(f"CREATE DATABASE IF NOT EXISTS {quote_ident(name)}")  # IF NOT EXISTS: a racing task
        return True


def quote_ident(name: str) -> str:
    return "`" + name.replace("\\", "\\\\").replace("`", "\\`") + "`"


def qualified(database: Optional[str], table: str) -> str:
    return f"{quote_ident(database)}.{quote_ident(table)}" if database else quote_ident(table)


def as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)
