# include/connectors/clickhouse/load.py
"""
ClickHouse sink. ClickHouse has no transactions, so each mode leans on the engine:

    append  - INSERT
    upsert  - INSERT into a *ReplacingMergeTree table: rows with the same ORDER BY
              key collapse to the latest version on merge (query with FINAL for an
              exact view). Any other engine is rejected - it would just duplicate rows.
    replace - load a staging table created AS the target, then EXCHANGE TABLES at
              finalize() - atomic, readers never see a partial table.

Table DDL comes from destination_options (validated in include/loaders/config.py): engine,
order_by, partition_by (explicit, may be null), primary_key, ttl, settings.
Column types come from include/mappers/type_mapper.py, which already wraps nullable
columns in Nullable(...) - in ClickHouse nullability is part of the type. Keep
ORDER BY columns NOT NULL in the source contract (primary keys always are).
prepare() = client.create_database (only with create_database: true) → self.create_table
(from the contract and destination_options, if missing) → self.check_drift (an existing table
must still match its contract, see base.check_drift) → self.add_columns (new contract columns)
- it never drops or retypes. The table methods work on the sink's own client and target, set
by prepare().

Drift compares system.columns types with the contract's, as the server spells them
(toTypeName(defaultValueOfTypeName(...))), so Nullable / Decimal spacing never shows as drift.
The key compared is the table's ORDER BY (system.tables.sorting_key) against order_by - it is
what ReplacingMergeTree de-duplicates on.
"""

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from include.connectors.base import (
    ConnectorValidationError,
    ConnParams,
    Endpoint,
    SinkConnector,
    TableLayout,
    WriteMode,
    check_drift,
    require_database,
)
from include.connectors.clickhouse.client import connect, create_database, qualified, quote_ident
from include.models import Row, TableSchema

logger = logging.getLogger(__name__)

STAGE_SUFFIX = "__dataflow_stage"


def build_create_table(database: Optional[str], table: str, schema: TableSchema, options: Dict[str, Any]) -> str:
    for key in ("engine", "order_by"):
        if not options.get(key):
            raise ConnectorValidationError(f"ClickHouse sink: destination_options.{key} is required")

    cols = ",\n    ".join(f"{quote_ident(c.name)} {c.type}" for c in schema.target_columns)
    sql = f"CREATE TABLE IF NOT EXISTS {qualified(database, table)} (\n    {cols}\n)"
    sql += f"\nENGINE = {options['engine']}"
    if options.get("partition_by"):
        sql += f"\nPARTITION BY {options['partition_by']}"
    if options.get("primary_key"):
        sql += f"\nPRIMARY KEY ({_expr_list(options['primary_key'])})"
    sql += f"\nORDER BY ({_expr_list(options['order_by'])})"
    if options.get("ttl"):
        sql += f"\nTTL {options['ttl']}"
    if options.get("settings"):
        sql += "\nSETTINGS " + ", ".join(f"{k} = {_setting(v)}" for k, v in options["settings"].items())
    return sql


def check_upsert_engine(engine: str, order_by: Any, primary_key: List[str]) -> None:
    if "ReplacingMergeTree" not in str(engine):
        raise ConnectorValidationError(
            f"ClickHouse upsert needs a ReplacingMergeTree engine (got {engine!r}) - "
            "rows are only de-duplicated by that engine; use write_mode append otherwise"
        )
    order_cols = [str(c).strip() for c in (order_by if isinstance(order_by, list) else [order_by])]
    if set(order_cols) != set(primary_key):
        logger.warning(
            "ClickHouse de-duplicates on ORDER BY %s, not primary_key %s - rows are replaced by the ORDER BY key",
            order_cols, primary_key,
        )


class ClickHouseSink(SinkConnector):
    def __init__(self, conn: ConnParams):
        super().__init__(conn)
        self._client = None
        self._mode: Optional[WriteMode] = None
        self._columns: List[str] = []
        self._sync_at_column: Optional[str] = None  # The runner's _sync_at
        self._database = ""
        self._table = ""
        self._write_table = ""  # = _table, or the staging table in replace mode

    def prepare(self, endpoint: Endpoint, schema: TableSchema, mode: WriteMode, primary_key: List[str]) -> None:
        options = endpoint.options
        if mode == "upsert":
            if not primary_key:
                raise ConnectorValidationError("upsert needs a primary_key")
            check_upsert_engine(options.get("engine", ""), options.get("order_by"), primary_key)

        self._database = require_database(endpoint, "ClickHouse", "destination")
        if self.conn.extra.get("create_database"):  # Test connections only - see client.py
            create_database(self.conn, self._database)
        self._client = connect(self.conn, self._database)
        self._mode = mode
        self._table = endpoint.table
        self._columns = [c.name for c in schema.target_columns]
        self._sync_at_column = next((c.name for c in schema.target_columns if c.auto_generated), None)
        target = qualified(self._database, self._table)

        if not self.create_table(schema, options):
            self.check_drift(schema, options)
        self.add_columns(schema)

        self._write_table = self._table
        if mode == "replace":
            self._write_table = f"{self._table}{STAGE_SUFFIX}"
            stage = qualified(self._database, self._write_table)
            self._client.command(f"DROP TABLE IF EXISTS {stage}")
            self._client.command(f"CREATE TABLE {stage} AS {target}")  # Same columns, engine and keys
        logger.info("Prepared %s (mode=%s, %d columns)", target, mode, len(self._columns))

    # --- The target table (prepare() sets the client and target first) ---

    def table_exists(self) -> bool:
        return bool(int(self._client.command(f"EXISTS TABLE {qualified(self._database, self._table)}")))

    def create_table(self, schema: TableSchema, options: Dict[str, Any]) -> bool:
        """Create the table from the contract if it's missing - True if created. An existing one is left as is"""
        if self.table_exists():
            return False
        # IF NOT EXISTS: a task racing this one may create it after the check
        self._client.command(build_create_table(self._database, self._table, schema, options))
        logger.info("Created table %s", qualified(self._database, self._table))
        return True

    def table_layout(self) -> TableLayout:
        """The target table's columns (system.columns) and ORDER BY (system.tables.sorting_key)"""
        params = {"db": self._database, "table": self._table}
        result = self._client.query(
            "SELECT name, type FROM system.columns WHERE database = %(db)s AND table = %(table)s ORDER BY position",
            parameters=params,
        )
        columns = {name: type_ for name, type_ in result.result_rows}
        result = self._client.query(
            "SELECT sorting_key FROM system.tables WHERE database = %(db)s AND name = %(table)s", parameters=params)
        sorting_key = result.result_rows[0][0] if result.result_rows else ""
        return TableLayout(columns, order_by_key(sorting_key), "ORDER BY")

    def contract_layout(self, schema: TableSchema, options: Dict[str, Any]) -> TableLayout:
        """The contract's columns as the server spells their types, and order_by from destination_options"""
        cols = schema.target_columns
        params = {f"t{i}": c.type for i, c in enumerate(cols)}
        sql = "SELECT " + ", ".join(f"toTypeName(defaultValueOfTypeName(%(t{i})s))" for i in range(len(cols)))
        spelled = self._client.query(sql, parameters=params).result_rows[0]
        return TableLayout({c.name: t for c, t in zip(cols, spelled, strict=True)},
                           order_by_key(_expr_list(options["order_by"])), "ORDER BY")

    def check_drift(self, schema: TableSchema, options: Dict[str, Any]) -> None:
        """An existing table must still match its contract - raises TableDriftError (base.check_drift)"""
        check_drift(qualified(self._database, self._table), self.table_layout(), self.contract_layout(schema, options))

    def add_columns(self, schema: TableSchema) -> List[str]:
        """Add the contract's columns the table doesn't have yet - add-only, never drops or retypes"""
        result = self._client.query(
            "SELECT name FROM system.columns WHERE database = %(db)s AND table = %(table)s",
            parameters={"db": self._database, "table": self._table},
        )
        existing = {row[0] for row in result.result_rows}
        added = [c for c in schema.target_columns if c.name not in existing]
        target = qualified(self._database, self._table)
        for col in added:
            logger.info("Adding column %s %s to %s", col.name, col.type, target)
            self._client.command(f"ALTER TABLE {target} ADD COLUMN IF NOT EXISTS {quote_ident(col.name)} {col.type}")
        return [c.name for c in added]

    def drop_table(self, endpoint: Endpoint, dry_run: bool) -> bool:
        """Drop the table and a leftover staging table - True if the table existed (make reset-table)"""
        self._database = require_database(endpoint, "ClickHouse", "destination")
        self._client = connect(self.conn, self._database)
        self._table = endpoint.table
        existed = self.table_exists()
        if not dry_run:
            for suffix in ("", STAGE_SUFFIX):
                self._client.command(f"DROP TABLE IF EXISTS {qualified(self._database, self._table + suffix)}")
        return existed

    # --- Key checks (include/sync/keys.py) ---

    def one_row_per_key(self, mode: WriteMode, primary_key: List[str]) -> bool:
        """Only upserts: a ReplacingMergeTree keeps one row per ORDER BY key; append keeps every row"""
        return mode == "upsert"

    def count_synced(self, sync_at: datetime) -> Optional[int]:
        """FINAL: counted as merged, so rows that will collapse later already count as one"""
        if not self._sync_at_column:
            return None
        utc = sync_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
        result = self._client.query(
            f"SELECT count() FROM {qualified(self._database, self._table)} FINAL "
            f"WHERE {quote_ident(self._sync_at_column)} = toDateTime64(%(sync_at)s, 6, 'UTC')",
            parameters={"sync_at": utc},
        )
        return int(result.result_rows[0][0])

    # --- Writing ---

    def write(self, rows: List[Row]) -> int:
        if not rows:
            return 0
        data = [[row.get(c) for c in self._columns] for row in rows]
        self._client.insert(self._write_table, data, column_names=self._columns, database=self._database)
        return len(rows)

    def finalize(self, success: bool) -> None:
        if self._client is None or self._mode != "replace":
            return  # append/upsert: inserted batches stay; the watermark is not saved on failure, so a retry re-reads
        target = qualified(self._database, self._table)
        stage = qualified(self._database, self._write_table)
        if success:
            self._client.command(f"EXCHANGE TABLES {target} AND {stage}")
        self._client.command(f"DROP TABLE IF EXISTS {stage}")  # After a swap: the previous data

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None


def order_by_key(expressions: str) -> tuple:
    """An ORDER BY list as comparable items: split on top-level commas, backticks and spaces dropped"""
    items, depth, current = [], 0, ""
    for ch in expressions.replace("`", "").replace(" ", ""):
        depth += {"(": 1, ")": -1}.get(ch, 0)
        if ch == "," and depth == 0:
            items.append(current)
            current = ""
        else:
            current += ch
    if current:
        items.append(current)
    if len(items) == 1 and items[0].startswith("tuple(") and items[0].endswith(")"):
        return order_by_key(items[0][len("tuple("):-1])  # ORDER BY tuple() / tuple(a, b)
    return tuple(items)


def _expr_list(value: Any) -> str:
    """order_by / primary_key: a list of columns or expressions, used verbatim"""
    items = value if isinstance(value, list) else [value]
    return ", ".join(str(v) for v in items)


def _setting(value: Any) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return str(value)
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"
