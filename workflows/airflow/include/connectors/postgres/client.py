# include/connectors/postgres/client.py
"""
PostgreSQL connectivity (psycopg2) and identifier quoting, shared by extract.py, load.py and the state store.

Same function names in every database client (mysql/client.py), so callers - the sinks,
`make connections` - don't care which database they're talking to:
    get_conn_config(conn)        the driver's connect arguments - pure, no connection
    connect(conn)                an open connection (the caller closes it)
    connection(conn)             with connection(conn) as db: ... - closed even on errors
    validate_conn(conn)          connect + SELECT 1; a ConnectorError says what failed
    create_database(conn, name)  if it doesn't exist - only on connections with create_database: true
    create_schema(db, name)      if it doesn't exist - on an open connection
"""

from contextlib import closing, contextmanager
from typing import Any, Dict, Iterator, Optional

from include.connectors.base import ConnectorConnectionError, ConnectorValidationError, ConnParams

MAINTENANCE_DB = "postgres"  # Where CREATE DATABASE runs - the target may not exist yet
APPLICATION_NAME_BYTES = 63  # Postgres keeps NAMEDATALEN - 1 bytes and silently drops the rest


def get_conn_config(conn: ConnParams, database: Optional[str] = None,
                    schema: Optional[str] = None) -> Dict[str, Any]:
    """
    psycopg2.connect arguments - every value from the connection (connections.yml), none defaulted
    here: a missing one raises. Session settings go in `options`: statement_timeout (the registry
    checks it's a whole number of ms), and search_path when a schema is given - the pipeline
    endpoint's (config.py checks it's a plain lowercase name), so unqualified names in a source's raw
    query resolve there. Without one the server's own search_path applies (validate_conn,
    create_database - they touch no tables).
    """
    options = f"-c statement_timeout={int(conn.require('statement_timeout'))}"
    if schema:
        options += f" -c search_path={schema}"
    return {
        "host": conn.require("host"),
        "port": conn.require("port"),
        "user": conn.require("login"),
        "password": conn.require("password"),
        "dbname": database or conn.require("database"),
        "sslmode": conn.require("sslmode"),
        "connect_timeout": int(conn.require("connect_timeout")),  # Seconds
        "options": options,
        "application_name": conn.label(APPLICATION_NAME_BYTES),  # pg_stat_activity, logs (%a)
    }


def connect(conn: ConnParams, database: Optional[str] = None, schema: Optional[str] = None):
    import psycopg2  # Lazy: only tasks that use Postgres need the driver

    return psycopg2.connect(**get_conn_config(conn, database, schema))


@contextmanager
def connection(conn: ConnParams, database: Optional[str] = None, schema: Optional[str] = None) -> Iterator[Any]:
    """psycopg2's own `with conn:` only ends the transaction - this closes the connection too"""
    with closing(connect(conn, database, schema)) as db:
        yield db


def validate_conn(conn: ConnParams) -> None:
    """Connect and run SELECT 1 - raises ConnectorError naming the cause"""
    import psycopg2

    where = f"{conn.host}:{conn.port}"
    try:
        with connection(conn) as db, db.cursor() as cur:
            cur.execute("SELECT 1")
    except psycopg2.OperationalError as e:
        # Connection failures carry no SQLSTATE - libpq's message is all there is
        message = str(e).strip()
        if "password authentication failed" in message or "no pg_hba.conf entry" in message:
            raise ConnectorValidationError(
                f"Postgres: login {conn.login!r} refused on {where} - check login/password") from e
        if "does not exist" in message and "database" in message:
            raise ConnectorValidationError(f"Postgres: database {conn.database!r} doesn't exist on {where}") from e
        if "could not connect" in message or "could not translate host name" in message or "timeout" in message:
            raise ConnectorConnectionError(f"Postgres: can't reach {where} - check host and port ({message})") from e
        raise ConnectorConnectionError(f"Postgres: {where}: {message}") from e


def create_database(conn: ConnParams, name: str) -> bool:
    """
    Create the database if it's missing - True if it was created. Only on a connection with
    create_database: true; elsewhere a missing database is an error, so a typo in a config's
    `database` fails the run instead of quietly filling a new database nobody reads.
    Postgres has no CREATE DATABASE IF NOT EXISTS, and it can't run in a transaction: check
    pg_database from the maintenance database, then create with autocommit.
    """
    with connection(conn, MAINTENANCE_DB) as db:
        db.autocommit = True
        with db.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,))
            if cur.fetchone():
                return False
            if not conn.extra.get("create_database"):
                raise ConnectorValidationError(
                    f"Postgres: database {name!r} doesn't exist on {conn.host} - create it, or "
                    "set create_database: true on the connection (test databases only)")
            cur.execute(f"CREATE DATABASE {quote_ident(name)}")
            return True


def create_schema(db: Any, name: str) -> bool:
    """
    Create the schema if it's missing, on an open connection - True if it was created. Checked
    first rather than CREATE SCHEMA IF NOT EXISTS: that one needs CREATE on the database even when
    the schema exists, and a sink's login often has only the schema's privileges.
    """
    with db.cursor() as cur:
        cur.execute("SELECT 1 FROM information_schema.schemata WHERE schema_name = %s", (name,))
        if cur.fetchone():
            return False
        cur.execute(f"CREATE SCHEMA IF NOT EXISTS {quote_ident(name)}")  # IF NOT EXISTS: a racing task
        return True


def quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def qualified(schema: Optional[str], table: str) -> str:
    return f"{quote_ident(schema)}.{quote_ident(table)}" if schema else quote_ident(table)
