# include/connectors/mysql/load.py
"""
MySQL sink:
    append  - INSERT
    upsert  - INSERT ... ON DUPLICATE KEY UPDATE (the table's PRIMARY KEY is the conflict key) -
              with a version column (the incremental_key), only when the incoming row isn't older
    replace - load a staging table (CREATE TABLE ... LIKE target), then at finalize()
              RENAME TABLE target TO old, stage TO target - atomic in MySQL, so readers
              never see an empty table
prepare() = client.create_database (only with create_database: true) → self.create_table
(from the contract, if missing) → self.check_drift (an existing table must still match its
contract, see base.check_drift) → self.add_columns (new contract columns; checked against
information_schema - MySQL has no ADD COLUMN IF NOT EXISTS) - it never drops or retypes.
The table methods work on the sink's own connection and target, set by prepare().

Drift compares information_schema's COLUMN_TYPE with the contract's type, both put in one
spelling by mysql_type() (lower case, int display widths dropped, integer → int ...). A temporary
table would let MySQL spell the contract's types itself, but needs CREATE TEMPORARY TABLES.
"""

import json
import logging
import re
from datetime import datetime
from typing import List, Optional

from include.connectors.base import (
    ConnectorValidationError,
    ConnParams,
    Endpoint,
    SinkConnector,
    TableLayout,
    WriteMode,
    check_drift,
    check_version_column,
    newer_or_same,
    require_database,
)
from include.connectors.mysql.client import connect, create_database, quote_ident
from include.models import Row, TableSchema

logger = logging.getLogger(__name__)

STAGE_SUFFIX = "__dataflow_stage"
OLD_SUFFIX = "__dataflow_old"

# Other names MySQL accepts for a type, → the name information_schema shows
TYPE_ALIASES = {"integer": "int", "bool": "tinyint(1)", "boolean": "tinyint(1)", "dec": "decimal",
                "numeric": "decimal", "fixed": "decimal", "real": "double", "double precision": "double"}
INT_DISPLAY_WIDTH = re.compile(r"^(tinyint|smallint|mediumint|int|bigint)\(\d+\)")  # int(11) before MySQL 8.0.19


def mysql_type(type_: str) -> str:
    """A column type in information_schema's spelling, so the table's and the contract's compare as strings"""
    spelled = re.sub(r"\s*,\s*", ",", " ".join(type_.lower().split()))
    spelled = TYPE_ALIASES.get(spelled, spelled)
    if spelled == "decimal":
        return "decimal(10,0)"
    if spelled != "tinyint(1)":
        spelled = INT_DISPLAY_WIDTH.sub(r"\1", spelled)
    return spelled


def _to_mysql(value):
    """Lists and dicts go into json columns as JSON text - MySQLdb would write a list as ('a', 'b')"""
    return json.dumps(value, default=str) if isinstance(value, (list, dict)) else value


def qualified(database: Optional[str], table: str) -> str:
    return f"{quote_ident(database)}.{quote_ident(table)}" if database else quote_ident(table)


def build_create_table(database: Optional[str], table: str, schema: TableSchema, primary_key: List[str]) -> str:
    cols = [
        f"{quote_ident(c.name)} {c.type}{'' if c.nullable else ' NOT NULL'}"
        for c in schema.target_columns
    ]
    if primary_key:
        cols.append(f"PRIMARY KEY ({', '.join(quote_ident(k) for k in primary_key)})")
    return f"CREATE TABLE IF NOT EXISTS {qualified(database, table)} (\n    " + ",\n    ".join(cols) + "\n)"


def build_insert(target: str, columns: List[str], mode: WriteMode, primary_key: List[str],
                 version_column: Optional[str] = None) -> str:
    """
    Single-row INSERT for cursor.executemany - mysqlclient rewrites it into multi-row INSERTs.
    version_column: each column becomes IF(<incoming isn't older>, new, old). MySQL has no WHERE
    on ON DUPLICATE KEY UPDATE and applies assignments left to right, so the version column goes
    last - every other column is decided against the stored version.
    """
    col_list = ", ".join(quote_ident(c) for c in columns)
    placeholders = ", ".join(["%s"] * len(columns))
    sql = f"INSERT INTO {target} ({col_list}) VALUES ({placeholders})"
    if mode != "upsert":
        return sql

    updates = [c for c in columns if c not in primary_key] or primary_key[:1]  # PK only: no-op update
    if version_column and version_column in updates:
        v = quote_ident(version_column)
        overwrite = newer_or_same(v, f"VALUES({v})")
        updates = [c for c in updates if c != version_column] + [version_column]
        sets = [f"{quote_ident(c)} = IF({overwrite}, VALUES({quote_ident(c)}), {quote_ident(c)})" for c in updates]
    else:
        sets = [f"{quote_ident(c)} = VALUES({quote_ident(c)})" for c in updates]
    return sql + " ON DUPLICATE KEY UPDATE " + ", ".join(sets)


class MySQLSink(SinkConnector):
    def __init__(self, conn: ConnParams):
        super().__init__(conn)
        self._db = None
        self._mode: Optional[WriteMode] = None
        self._database = ""
        self._table = ""
        self._target = ""
        self._columns: List[str] = []
        self._sync_at_column: Optional[str] = None  # The runner's _sync_at
        self._write_target = ""
        self._insert_sql = ""

    def prepare(self, endpoint: Endpoint, schema: TableSchema, mode: WriteMode, primary_key: List[str]) -> None:
        if mode == "upsert" and not primary_key:
            raise ConnectorValidationError("upsert needs a primary_key")

        self._database = require_database(endpoint, "MySQL", "destination")
        if self.conn.extra.get("create_database"):  # Test connections only - see client.py
            create_database(self.conn, self._database)
        self._db = connect(self.conn, self._database)  # Tables are also qualified below
        self._mode = mode
        self._table = endpoint.table
        self._columns = [c.name for c in schema.target_columns]
        self._sync_at_column = next((c.name for c in schema.target_columns if c.auto_generated), None)
        self._target = target = qualified(self._database, self._table)

        if not self.create_table(schema, primary_key):
            self.check_drift(schema, primary_key)
        self.add_columns(schema)

        with self._db.cursor() as cur:
            self._write_target = target
            if mode == "replace":
                self._write_target = qualified(self._database, f"{self._table}{STAGE_SUFFIX}")
                cur.execute(f"DROP TABLE IF EXISTS {self._write_target}")
                cur.execute(f"DROP TABLE IF EXISTS {qualified(self._database, self._table + OLD_SUFFIX)}")
                cur.execute(f"CREATE TABLE {self._write_target} LIKE {target}")
        self._db.commit()

        self._insert_sql = build_insert(self._write_target, self._columns, "append" if mode == "replace" else mode,
                                        primary_key, check_version_column(endpoint, self._columns, mode))
        logger.info("Prepared %s (mode=%s, %d columns)", target, mode, len(self._columns))

    # --- The target table (prepare() sets the connection and target first) ---

    def table_exists(self) -> bool:
        with self._db.cursor() as cur:
            cur.execute("SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
                        (self._database, self._table))
            return cur.fetchone() is not None

    def create_table(self, schema: TableSchema, primary_key: List[str]) -> bool:
        """Create the table from the contract if it's missing - True if created. An existing one is left as is"""
        if self.table_exists():
            return False
        with self._db.cursor() as cur:
            # IF NOT EXISTS: a task racing this one may create it after the check
            cur.execute(build_create_table(self._database, self._table, schema, primary_key))
        logger.info("Created table %s", self._target)
        return True

    def table_layout(self) -> TableLayout:
        """The target table's columns (mysql_type spelling) and primary key, from information_schema"""
        with self._db.cursor() as cur:
            cur.execute("SELECT COLUMN_NAME, COLUMN_TYPE FROM information_schema.COLUMNS "
                        "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s ORDER BY ORDINAL_POSITION",
                        (self._database, self._table))
            columns = {name: mysql_type(type_) for name, type_ in cur.fetchall()}
            cur.execute("SELECT COLUMN_NAME FROM information_schema.KEY_COLUMN_USAGE "
                        "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND CONSTRAINT_NAME = 'PRIMARY' "
                        "ORDER BY ORDINAL_POSITION", (self._database, self._table))
            key = tuple(row[0] for row in cur.fetchall())
        return TableLayout(columns, key)

    def check_drift(self, schema: TableSchema, primary_key: List[str]) -> None:
        """An existing table must still match its contract - raises TableDriftError (base.check_drift)"""
        contract = TableLayout({c.name: mysql_type(c.type) for c in schema.target_columns}, tuple(primary_key))
        check_drift(self._target, self.table_layout(), contract)

    def add_columns(self, schema: TableSchema) -> List[str]:
        """Add the contract's columns the table doesn't have yet (nullable) - add-only, never drops or retypes"""
        with self._db.cursor() as cur:
            cur.execute("SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                        "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s", (self._database, self._table))
            existing = {row[0] for row in cur.fetchall()}
            added = [c for c in schema.target_columns if c.name not in existing]
            for col in added:
                logger.info("Adding column %s %s to %s", col.name, col.type, self._target)
                cur.execute(f"ALTER TABLE {self._target} ADD COLUMN {quote_ident(col.name)} {col.type}")
        return [c.name for c in added]

    def drop_table(self, endpoint: Endpoint, dry_run: bool) -> bool:
        """Drop the table and leftover stage / old tables - True if the table existed (make reset-table)"""
        self._database = require_database(endpoint, "MySQL", "destination")
        self._db = connect(self.conn, self._database)
        self._table = endpoint.table
        self._target = qualified(self._database, self._table)
        existed = self.table_exists()
        if not dry_run:
            with self._db.cursor() as cur:
                for suffix in ("", STAGE_SUFFIX, OLD_SUFFIX):
                    cur.execute(f"DROP TABLE IF EXISTS {qualified(self._database, self._table + suffix)}")
            self._db.commit()
        return existed

    # --- Key checks (include/sync/keys.py) ---

    def one_row_per_key(self, mode: WriteMode, primary_key: List[str]) -> bool:
        """A table with a primary_key has a PRIMARY KEY constraint - one row per key in every mode"""
        return bool(primary_key)

    def count_synced(self, sync_at: datetime) -> Optional[int]:
        if not self._sync_at_column:
            return None
        with self._db.cursor() as cur:  # The same value write() sent, so it compares equal
            cur.execute(f"SELECT COUNT(*) FROM {self._target} WHERE {quote_ident(self._sync_at_column)} = %s",
                        (_to_mysql(sync_at),))
            return cur.fetchone()[0]

    # --- Writing ---

    def write(self, rows: List[Row]) -> int:
        if not rows:
            return 0
        values = [tuple(_to_mysql(row.get(c)) for c in self._columns) for row in rows]
        with self._db.cursor() as cur:
            cur.executemany(self._insert_sql, values)
        self._db.commit()  # Per batch - a failed run resumes from the saved watermark
        return len(rows)

    def finalize(self, success: bool) -> None:
        if self._db is None:
            return
        if not success:
            self._db.rollback()
        if self._mode != "replace":
            return
        target = qualified(self._database, self._table)
        old = qualified(self._database, self._table + OLD_SUFFIX)
        with self._db.cursor() as cur:
            if success:
                cur.execute(f"RENAME TABLE {target} TO {old}, {self._write_target} TO {target}")
                cur.execute(f"DROP TABLE {old}")
            else:
                cur.execute(f"DROP TABLE IF EXISTS {self._write_target}")
        self._db.commit()

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None
