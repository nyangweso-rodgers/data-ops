# include/connectors/postgres/load.py
"""
PostgreSQL sink:
    append  - INSERT
    upsert  - INSERT ... ON CONFLICT (primary_key) DO UPDATE - with a version column (the
              incremental_key), only WHERE the incoming row isn't older than the stored one
    replace - load into a staging table, then TRUNCATE + INSERT ... SELECT in one
              transaction at finalize(), so readers never see an empty table
prepare() = client.create_database (only with create_database: true) → client.create_schema
→ self.create_table (from the contract, if missing) → self.check_drift (an existing table must
still match its contract, see base.check_drift) → self.add_columns (new contract columns) - it
never drops or retypes. The table methods work on the sink's own connection and target, set by
prepare().

Drift compares types as Postgres spells them (format_type: varchar(255) is "character varying(255)").
The contract's spelling comes from Postgres too: its columns are created as a temporary table in
the same transaction, read back and dropped.
"""

import logging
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
from include.connectors.postgres.client import connect, create_database, create_schema, qualified, quote_ident
from include.models import Row, TableSchema

logger = logging.getLogger(__name__)

DRIFT_PROBE_SUFFIX = "__dataflow_drift"  # The temporary table that spells the contract's types

# A relation's columns, typed as Postgres prints them, and its primary key in key order
COLUMNS_SQL = (
    "SELECT a.attname, format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
    "WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum"
)
KEY_SQL = (
    "SELECT a.attname FROM pg_index i "
    "CROSS JOIN LATERAL unnest(i.indkey::int2[]) WITH ORDINALITY AS k(attnum, ord) "
    "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum "
    "WHERE i.indrelid = %s::regclass AND i.indisprimary ORDER BY k.ord"
)


def build_create_table(schema_name: Optional[str], table: str, schema: TableSchema, primary_key: List[str]) -> str:
    cols = [
        f"{quote_ident(c.name)} {c.type}{'' if c.nullable else ' NOT NULL'}"
        for c in schema.target_columns
    ]
    if primary_key:
        cols.append(f"PRIMARY KEY ({', '.join(quote_ident(k) for k in primary_key)})")
    return f"CREATE TABLE IF NOT EXISTS {qualified(schema_name, table)} (\n    " + ",\n    ".join(cols) + "\n)"


def build_insert(target: str, columns: List[str], mode: WriteMode, primary_key: List[str],
                 version_column: Optional[str] = None) -> str:
    """
    INSERT ... VALUES %s (for psycopg2.extras.execute_values), with ON CONFLICT for upserts.
    version_column: the update only happens when the incoming row isn't older (see Endpoint).
    """
    col_list = ", ".join(quote_ident(c) for c in columns)
    if mode != "upsert":
        return f"INSERT INTO {target} ({col_list}) VALUES %s"

    sql = f"INSERT INTO {target} AS t ({col_list}) VALUES %s"
    updates = [c for c in columns if c not in primary_key]
    conflict = ", ".join(quote_ident(k) for k in primary_key)
    if not updates:
        return sql + f" ON CONFLICT ({conflict}) DO NOTHING"
    sets = ", ".join(f"{quote_ident(c)} = EXCLUDED.{quote_ident(c)}" for c in updates)
    sql += f" ON CONFLICT ({conflict}) DO UPDATE SET {sets}"
    if version_column:
        v = quote_ident(version_column)
        sql += f" WHERE {newer_or_same(f't.{v}', f'EXCLUDED.{v}')}"
    return sql


class PostgresSink(SinkConnector):
    def __init__(self, conn: ConnParams):
        super().__init__(conn)
        self._db = None
        self._mode: Optional[WriteMode] = None
        self._columns: List[str] = []
        self._json_columns: set = set()  # json/jsonb targets: dicts and lists are sent as JSON
        self._sync_at_column: Optional[str] = None  # The runner's _sync_at
        self._schema_name: Optional[str] = None  # None = the session's search_path
        self._table = ""
        self._target = ""
        self._write_target = ""  # = _target, or the staging table in replace mode
        self._insert_sql = ""

    def prepare(self, endpoint: Endpoint, schema: TableSchema, mode: WriteMode, primary_key: List[str]) -> None:
        if mode == "upsert" and not primary_key:
            raise ConnectorValidationError("upsert needs a primary_key")

        database = require_database(endpoint, "Postgres", "destination")
        if self.conn.extra.get("create_database"):  # Test connections only - see client.py
            create_database(self.conn, database)
        self._db = connect(self.conn, database, endpoint.schema)
        self._mode = mode
        self._columns = [c.name for c in schema.target_columns]
        self._json_columns = {c.name for c in schema.target_columns if c.type in ("json", "jsonb")}
        self._sync_at_column = next((c.name for c in schema.target_columns if c.auto_generated), None)
        self._schema_name, self._table = endpoint.schema, endpoint.table
        self._target = qualified(self._schema_name, self._table)

        if self._schema_name:
            create_schema(self._db, self._schema_name)
        if not self.create_table(schema, primary_key):
            self.check_drift(schema, primary_key)
        self.add_columns(schema)

        with self._db.cursor() as cur:
            self._write_target = self._target
            if mode == "replace":
                stage = f"{endpoint.table}__dataflow_stage"
                self._write_target = qualified(endpoint.schema, stage)
                cur.execute(f"DROP TABLE IF EXISTS {self._write_target}")
                cur.execute(f"CREATE TABLE {self._write_target} (LIKE {self._target} INCLUDING DEFAULTS)")
        self._db.commit()

        self._insert_sql = build_insert(self._write_target, self._columns, "append" if mode == "replace" else mode,
                                        primary_key, check_version_column(endpoint, self._columns, mode))
        logger.info("Prepared %s (mode=%s, %d columns)", self._target, mode, len(self._columns))

    # --- The target table (prepare() sets the connection and target first) ---

    def table_exists(self) -> bool:
        with self._db.cursor() as cur:
            cur.execute("SELECT 1 FROM information_schema.tables "
                        "WHERE table_schema = COALESCE(%s, current_schema()) AND table_name = %s",
                        (self._schema_name, self._table))
            return cur.fetchone() is not None

    def create_table(self, schema: TableSchema, primary_key: List[str]) -> bool:
        """Create the table from the contract if it's missing - True if created. An existing one is left as is"""
        if self.table_exists():
            return False
        with self._db.cursor() as cur:
            # IF NOT EXISTS: a task racing this one may create it after the check
            cur.execute(build_create_table(self._schema_name, self._table, schema, primary_key))
        logger.info("Created table %s", self._target)
        return True

    def table_layout(self, relation: Optional[str] = None) -> TableLayout:
        """The target table's (or another relation's) columns, as Postgres spells their types, and primary key"""
        with self._db.cursor() as cur:
            cur.execute(COLUMNS_SQL, (relation or self._target,))
            columns = {name: type_ for name, type_ in cur.fetchall()}
            cur.execute(KEY_SQL, (relation or self._target,))
            key = tuple(row[0] for row in cur.fetchall())
        return TableLayout(columns, key)

    def contract_layout(self, schema: TableSchema, primary_key: List[str]) -> TableLayout:
        """The contract's columns as Postgres spells them - created as a temporary table, read back, dropped"""
        probe_name = f"{self._table}{DRIFT_PROBE_SUFFIX}"
        probe = qualified("pg_temp", probe_name)
        with self._db.cursor() as cur:
            cur.execute(f"DROP TABLE IF EXISTS {probe}")
            cur.execute(build_create_table("pg_temp", probe_name, schema, []))
        try:
            columns = self.table_layout(probe).columns
        finally:
            with self._db.cursor() as cur:
                cur.execute(f"DROP TABLE IF EXISTS {probe}")
        return TableLayout(columns, tuple(primary_key))

    def check_drift(self, schema: TableSchema, primary_key: List[str]) -> None:
        """An existing table must still match its contract - raises TableDriftError (base.check_drift)"""
        check_drift(self._target, self.table_layout(), self.contract_layout(schema, primary_key))

    def add_columns(self, schema: TableSchema) -> List[str]:
        """Add the contract's columns the table doesn't have yet (nullable) - add-only, never drops or retypes"""
        with self._db.cursor() as cur:
            cur.execute("SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = COALESCE(%s, current_schema()) AND table_name = %s",
                        (self._schema_name, self._table))
            existing = {row[0] for row in cur.fetchall()}
            added = [c for c in schema.target_columns if c.name not in existing]
            for col in added:
                logger.info("Adding column %s %s to %s", col.name, col.type, self._target)
                cur.execute(f"ALTER TABLE {self._target} ADD COLUMN IF NOT EXISTS {quote_ident(col.name)} {col.type}")
        return [c.name for c in added]

    def drop_table(self, endpoint: Endpoint, dry_run: bool) -> bool:
        """Drop the table and a leftover staging table - True if the table existed (make reset-table)"""
        self._db = connect(self.conn, require_database(endpoint, "Postgres", "destination"), endpoint.schema)
        self._schema_name, self._table = endpoint.schema, endpoint.table
        self._target = qualified(self._schema_name, self._table)
        existed = self.table_exists()
        if not dry_run:
            with self._db.cursor() as cur:
                cur.execute(f"DROP TABLE IF EXISTS {self._target}")
                cur.execute(f"DROP TABLE IF EXISTS {qualified(self._schema_name, f'{self._table}__dataflow_stage')}")
            self._db.commit()
        return existed

    # --- Key checks (include/sync/keys.py) ---

    def one_row_per_key(self, mode: WriteMode, primary_key: List[str]) -> bool:
        """A table with a primary_key has a PRIMARY KEY constraint - one row per key in every mode"""
        return bool(primary_key)

    def count_synced(self, sync_at: datetime) -> Optional[int]:
        if not self._sync_at_column:
            return None
        with self._db.cursor() as cur:
            cur.execute(f"SELECT count(*) FROM {self._target} WHERE {quote_ident(self._sync_at_column)} = %s",
                        (sync_at,))
            return cur.fetchone()[0]

    # --- Writing ---

    def write(self, rows: List[Row]) -> int:
        if not rows:
            return 0
        from psycopg2.extras import Json, execute_values

        json_columns = self._json_columns
        values = [tuple(Json(row[c]) if c in json_columns and isinstance(row.get(c), (dict, list)) else row.get(c)
                        for c in self._columns) for row in rows]
        with self._db.cursor() as cur:
            execute_values(cur, self._insert_sql, values, page_size=1000)
        self._db.commit()  # Per batch - a failed run resumes from the saved watermark
        return len(rows)

    def finalize(self, success: bool) -> None:
        if self._db is None:
            return
        if self._mode == "replace":
            if success:
                cols = ", ".join(quote_ident(c) for c in self._columns)
                with self._db.cursor() as cur:
                    cur.execute(f"TRUNCATE {self._target}")
                    cur.execute(f"INSERT INTO {self._target} ({cols}) SELECT {cols} FROM {self._write_target}")
                    cur.execute(f"DROP TABLE {self._write_target}")
                self._db.commit()
            else:
                self._db.rollback()
                with self._db.cursor() as cur:
                    cur.execute(f"DROP TABLE IF EXISTS {self._write_target}")
                self._db.commit()
        elif not success:
            self._db.rollback()

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None
