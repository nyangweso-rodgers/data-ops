# include/connectors/bigquery/load.py
"""
BigQuery sink - a warehouse, so no row-level upserts. Every batch is a load job
(free, no streaming buffer):

    append  - load jobs straight into the target (WRITE_APPEND). A key synced
              again is a new row; the latest row per key is a query-time concern
              (ROW_NUMBER() OVER (PARTITION BY <key> ORDER BY <version> DESC,
              _sync_at DESC) = 1) for BI / dbt, not the ETL's.
    replace - load jobs into a staging table, then at finalize() one transaction:
              DELETE all + INSERT ... SELECT - readers never see an empty table

upsert is rejected by include/loaders/config.py (SINK_WRITE_MODES): a MERGE scans
the target on every run, which is what warehouses are worst at.

Staging tables (<table>__dataflow_stage) expire after a day, so a killed task
leaves nothing behind for long. Load jobs count toward BigQuery's per-table
daily quota (1,500) - size batch_size so runs × batches stay well below it.

prepare() = client.create_schema (the dataset, if missing) → self.create_table (from the
contract, destination_options partition_by / cluster_by, if missing) → self.check_drift (an
existing table must still match its contract, see base.check_drift) → self.add_columns (new
contract columns, ADD COLUMN IF NOT EXISTS, always NULLABLE) - it never drops or retypes.
The table methods work on the sink's own client and target, set by prepare().

Drift compares the table's schema with the contract's types, both spelled by bigquery_type()
(the API's legacy names INTEGER / FLOAT / BOOLEAN → INT64 / FLOAT64 / BOOL, REPEATED → ARRAY<>,
precision and scale as NUMERIC(p,s)). No key is compared: BigQuery tables here have none.
"""

import base64
import json
import logging
import re
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, Dict, List, Optional

from include.connectors.base import (
    ConnectorConnectionError,
    ConnectorValidationError,
    ConnParams,
    Endpoint,
    SinkConnector,
    TableLayout,
    WriteMode,
    check_drift,
)
from include.connectors.bigquery.client import connect, create_schema, quote_ident, table_id, table_ref
from include.models import Row, TableSchema

logger = logging.getLogger(__name__)

STAGE_SUFFIX = "__dataflow_stage"
WRITE_MODES = ("append", "replace")

LEGACY_TYPE_NAMES = {"INTEGER": "INT64", "FLOAT": "FLOAT64", "BOOLEAN": "BOOL", "RECORD": "STRUCT"}


def bigquery_type(type_: str) -> str:
    """A contract type in one spelling: upper case, no spaces, standard names (INTEGER → INT64)"""
    spelled = re.sub(r"\s+", "", type_.upper())
    array = re.fullmatch(r"ARRAY<(.+)>", spelled)
    if array:
        return f"ARRAY<{bigquery_type(array.group(1))}>"
    base, paren, params = spelled.partition("(")
    return LEGACY_TYPE_NAMES.get(base, base) + paren + params


def field_type(field) -> str:
    """A table field (google.cloud.bigquery.SchemaField) in bigquery_type()'s spelling"""
    spelled = LEGACY_TYPE_NAMES.get(field.field_type, field.field_type)
    if field.precision is not None:
        spelled += f"({field.precision},{field.scale or 0})"
    elif field.max_length is not None:
        spelled += f"({field.max_length})"
    return f"ARRAY<{spelled}>" if field.mode == "REPEATED" else spelled


def build_create_table(ref: str, schema: TableSchema, options: Dict[str, Any]) -> str:
    cols = ",\n    ".join(
        f"{quote_ident(c.name)} {c.type}{'' if c.nullable else ' NOT NULL'}" for c in schema.target_columns
    )
    sql = f"CREATE TABLE IF NOT EXISTS {ref} (\n    {cols}\n)"
    if options.get("partition_by"):
        sql += f"\nPARTITION BY {options['partition_by']}"
    if options.get("cluster_by"):
        cluster = options["cluster_by"] if isinstance(options["cluster_by"], list) else [options["cluster_by"]]
        sql += "\nCLUSTER BY " + ", ".join(quote_ident(c) for c in cluster)
    return sql


def build_add_columns(ref: str, schema: TableSchema, existing: set) -> Optional[str]:
    missing = [c for c in schema.target_columns if c.name not in existing]
    if not missing:
        return None
    adds = ", ".join(f"ADD COLUMN IF NOT EXISTS {quote_ident(c.name)} {c.type}" for c in missing)
    return f"ALTER TABLE {ref} {adds}"


def build_replace(target: str, stage: str, columns: List[str]) -> str:
    cols = ", ".join(quote_ident(c) for c in columns)
    return (
        "BEGIN TRANSACTION;\n"
        f"DELETE FROM {target} WHERE TRUE;\n"
        f"INSERT INTO {target} ({cols}) SELECT {cols} FROM {stage};\n"
        "COMMIT TRANSACTION;"
    )


def to_json_rows(rows: List[Row], columns: List[str]) -> List[Dict[str, Any]]:
    """JSON-safe rows for load_table_from_json (datetimes → ISO strings, Decimal → str, ...)"""
    return [json.loads(json.dumps({c: row.get(c) for c in columns}, default=_json_default)) for row in rows]


class BigQuerySink(SinkConnector):
    def __init__(self, conn: ConnParams):
        super().__init__(conn)
        self._client = None
        self._mode: Optional[WriteMode] = None
        self._columns: List[str] = []
        self._target = ""  # Quoted ref for SQL
        self._target_id = ""  # Unquoted project.dataset.table, for the API
        self._stage = ""
        self._write_id = ""  # Unquoted id of the table load jobs write to
        self._write_schema = None

    def prepare(self, endpoint: Endpoint, schema: TableSchema, mode: WriteMode, primary_key: List[str]) -> None:
        if mode not in WRITE_MODES:
            raise ConnectorValidationError(f"BigQuery sink supports {list(WRITE_MODES)}, not {mode!r} - use append and "
                                           "pick the latest row per key at query time")

        self._client = connect(self.conn, endpoint.database)
        project = endpoint.database or self._client.project
        dataset = endpoint.schema
        self._mode = mode
        self._columns = [c.name for c in schema.target_columns]
        self._target = table_ref(project, dataset, endpoint.table)
        self._target_id = table_id(project, dataset, endpoint.table)

        create_schema(self._client, project, dataset)
        if not self.create_table(schema, endpoint.options):
            self.check_drift(schema)
        self.add_columns(schema)

        if mode == "append":
            self._write_id = table_id(project, dataset, endpoint.table)
        else:
            stage_name = f"{endpoint.table}{STAGE_SUFFIX}"
            self._stage = table_ref(project, dataset, stage_name)
            self._write_id = table_id(project, dataset, stage_name)
            self._run(
                f"CREATE OR REPLACE TABLE {self._stage} LIKE {self._target}\n"
                "OPTIONS (expiration_timestamp = TIMESTAMP_ADD(CURRENT_TIMESTAMP(), INTERVAL 1 DAY))"
            )

        self._write_schema = self._client.get_table(self._write_id).schema  # Explicit - never autodetect
        logger.info("Prepared %s (mode=%s, %d columns)", self._target, mode, len(self._columns))

    def write(self, rows: List[Row]) -> int:
        if not rows:
            return 0
        from google.cloud import bigquery

        job = self._client.load_table_from_json(
            to_json_rows(rows, self._columns),
            self._write_id,
            job_config=bigquery.LoadJobConfig(
                schema=self._write_schema,
                write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
                source_format=bigquery.SourceFormat.NEWLINE_DELIMITED_JSON,
            ),
        )
        try:
            job.result()
        except Exception as e:
            # Google's errors carry the HTTP status: 429 / 5xx = the service, which may pass; anything
            # else (invalid rows, schema mismatch, no permission) fails the same way again
            status = getattr(e, "code", None)
            passing = isinstance(status, int) and (status == 429 or status >= 500)
            kind = ConnectorConnectionError if passing else ConnectorValidationError
            raise kind(f"BigQuery load into {self._write_id} failed: {e} - {job.errors}") from e
        return len(rows)

    def finalize(self, success: bool) -> None:
        if self._client is None or self._mode == "append":
            return  # Loaded batches stay; the watermark is not saved on failure, so a retry re-reads
        try:
            if success:
                self._run(build_replace(self._target, self._stage, self._columns))
        finally:
            self._run(f"DROP TABLE IF EXISTS {self._stage}")

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    # --- The target table (prepare() sets the client and target first) ---

    def table_exists(self) -> bool:
        from google.api_core.exceptions import NotFound

        try:
            self._client.get_table(self._target_id)
            return True
        except NotFound:
            return False

    def create_table(self, schema: TableSchema, options: Dict[str, Any]) -> bool:
        """Create the table from the contract if it's missing - True if created. An existing one is left as is"""
        if self.table_exists():
            return False
        self._run(build_create_table(self._target, schema, options))  # IF NOT EXISTS: a racing task
        logger.info("Created table %s", self._target_id)
        return True

    def table_layout(self) -> TableLayout:
        """The target table's columns, in bigquery_type() spelling - no key (BigQuery tables here have none)"""
        return TableLayout({f.name: field_type(f) for f in self._client.get_table(self._target_id).schema})

    def check_drift(self, schema: TableSchema) -> None:
        """An existing table must still match its contract - raises TableDriftError (base.check_drift)"""
        contract = TableLayout({c.name: bigquery_type(c.type) for c in schema.target_columns})
        check_drift(self._target_id, self.table_layout(), contract)

    def add_columns(self, schema: TableSchema) -> List[str]:
        """Add the contract's columns the table doesn't have yet (NULLABLE) - add-only, never drops or retypes"""
        existing = {f.name for f in self._client.get_table(self._target_id).schema}
        alter = build_add_columns(self._target, schema, existing)
        if alter:
            logger.info("Adding columns to %s: %s", self._target_id, alter)
            self._run(alter)
        return [c.name for c in schema.target_columns if c.name not in existing]

    def drop_table(self, endpoint: Endpoint, dry_run: bool) -> bool:
        """Delete the table and a leftover staging table - True if the table existed (make reset-table)"""
        self._client = connect(self.conn, endpoint.database)
        project = endpoint.database or self._client.project
        self._target_id = table_id(project, endpoint.schema, endpoint.table)
        existed = self.table_exists()
        if not dry_run:
            for name in (endpoint.table, f"{endpoint.table}{STAGE_SUFFIX}"):
                self._client.delete_table(table_id(project, endpoint.schema, name), not_found_ok=True)
        return existed

    def _run(self, sql: str):
        logger.debug("BigQuery: %s", sql)
        return self._client.query(sql).result()


def _json_default(value: Any) -> Any:
    """json.dumps(default=...) for BigQuery load-job rows: datetime → ISO, Decimal → exact string, bytes → base64"""
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)  # str, not float - keeps precision
    if isinstance(value, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, (set, frozenset, tuple)):
        return list(value)
    raise TypeError(f"{type(value).__name__} is not JSON serializable")
