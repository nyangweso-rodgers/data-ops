# include/connectors/mysql/client.py
"""
MySQL connectivity (mysqlclient / MySQLdb - already in the Airflow image) and identifier quoting.

Same function names in every database client (postgres/client.py), so callers - the sinks,
`make connections` - don't care which database they're talking to:
    get_conn_config(conn)        the driver's connect arguments - pure, no connection
    connect(conn)                an open connection (the caller closes it)
    connection(conn)             with connection(conn) as db: ... - closed even on errors
    validate_conn(conn)          connect + SELECT 1; a ConnectorError says what failed
    create_database(conn, name)  if it doesn't exist - only on connections with create_database: true
"""

from contextlib import closing, contextmanager
from typing import Any, Dict, Iterator, Optional

from include.connectors.base import ConnectorConnectionError, ConnectorValidationError, ConnParams

# MySQL error codes validate_conn explains - anything else is reported as MySQL says it
CANT_REACH = {2002, 2003, 2005, 2006, 2013}  # socket, host down, unknown host, gone away, lost connection
ACCESS_DENIED = {1044, 1045}
UNKNOWN_DATABASE = 1049


def get_conn_config(conn: ConnParams, database: Optional[str] = None) -> Dict[str, Any]:
    """
    MySQLdb.connect arguments - every value from the connection (connections.yml), none defaulted
    here: a missing one raises. database: overrides the connection's; "" connects to no database.
    """
    config = {
        "host": conn.require("host"),
        "port": conn.require("port"),
        "user": conn.require("login"),
        "passwd": conn.require("password"),
        "db": conn.require("database") if database is None else database,
        "charset": conn.require("charset"),
        "connect_timeout": int(conn.require("connect_timeout")),  # Seconds
        "read_timeout": int(conn.require("read_timeout")),
    }
    if conn.extra.get("write_timeout") is not None:  # Optional - the driver's own behaviour without it
        config["write_timeout"] = int(conn.extra["write_timeout"])
    return config


def connect(conn: ConnParams, database: Optional[str] = None, streaming: bool = False):
    """streaming=True uses an unbuffered server-side cursor (SSCursor) so large reads don't load into memory"""
    import MySQLdb  # Lazy: only tasks that use MySQL need the driver
    from MySQLdb.cursors import Cursor, SSCursor

    return MySQLdb.connect(**get_conn_config(conn, database), cursorclass=SSCursor if streaming else Cursor)


@contextmanager
def connection(conn: ConnParams, database: Optional[str] = None, streaming: bool = False) -> Iterator[Any]:
    with closing(connect(conn, database, streaming)) as db:
        yield db


def validate_conn(conn: ConnParams) -> None:
    """Connect and run SELECT 1 - raises ConnectorError naming the cause (host, login, database)"""
    import MySQLdb

    where = f"{conn.host}:{conn.port}"
    try:
        with connection(conn) as db:
            cur = db.cursor()
            cur.execute("SELECT 1")
            cur.fetchall()
    except MySQLdb.OperationalError as e:
        code = e.args[0] if e.args else None
        if code in CANT_REACH:
            raise ConnectorConnectionError(f"MySQL: can't reach {where} - check host and port ({e})") from e
        if code in ACCESS_DENIED:
            raise ConnectorValidationError(
                f"MySQL: login {conn.login!r} refused on {where} - check login/password") from e
        if code == UNKNOWN_DATABASE:
            raise ConnectorValidationError(f"MySQL: database {conn.database!r} doesn't exist on {where}") from e
        raise ConnectorConnectionError(f"MySQL: {where}: {e}") from e


def create_database(conn: ConnParams, name: str) -> bool:
    """
    Create the database if it's missing - True if it was created. Only on a connection with
    create_database: true; elsewhere a missing database is an error, so a typo in a config's
    `database` fails the run instead of quietly filling a new database nobody reads.
    """
    with connection(conn, database="") as db:  # No default database - it may be the missing one
        cur = db.cursor()
        cur.execute("SELECT 1 FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = %s", (name,))
        if cur.fetchone():
            return False
        if not conn.extra.get("create_database"):
            raise ConnectorValidationError(f"MySQL: database {name!r} doesn't exist on {conn.host} - create it, or set "
                                           "create_database: true on the connection (test databases only)")
        cur.execute(f"CREATE DATABASE IF NOT EXISTS {quote_ident(name)}")  # IF NOT EXISTS: a racing task
        return True


def quote_ident(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"
