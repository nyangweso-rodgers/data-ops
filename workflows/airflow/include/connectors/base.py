# include/connectors/base.py
"""
Source / sink interfaces - every connector implements one or both.

Layout - one package per system, split by responsibility:
    include/connectors/<system>/client.py   - establishes and manages connectivity
    include/connectors/<system>/extract.py  - SourceConnector: reads from the system
    include/connectors/<system>/load.py     - SinkConnector: writes into the system
APIs share include/connectors/apis/{client,extract}.py (HTTP session, retries,
JSON → row) and live under include/connectors/apis/<api>/.

DESIGN PRINCIPLES (same as the Dagster connectors):
- Pure Python - rows are List[Dict[str, Any]], no pandas
- Streaming-first - read() yields batches, never the full table
- Orchestrator-agnostic - connectors get ConnParams, never an Airflow/Dagster object

Row keys:
- read() yields rows keyed by SOURCE column names (the keys of schema source.columns)
- write() receives rows keyed by TARGET column names (schema targets.<sink>.columns)
The runner (include/sync/runner.py) does the renaming in between.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Literal, Optional, Tuple

from include.models import Row, SourceColumn, TableSchema

WriteMode = Literal["append", "upsert", "replace"]
SIDES = ("source", "destination")


class ConnectorError(Exception):
    """
    Base of every connector error - never raised itself: raise one of the two kinds below, so
    the error says whether a retry can help (include/sync/errors.py reads the kind). `side` is
    source or destination; the runner fills it in when the connector didn't.
    """

    def __init__(self, message: str, *, side: Optional[str] = None):
        super().__init__(message)
        if side is not None and side not in SIDES:
            raise ValueError(f"side must be one of {SIDES}, got {side!r}")
        self.side = side


class ConnectorValidationError(ConnectorError):
    """Config, contract or data is wrong - the same run fails the same way, so it is never retried"""


class ConnectorConnectionError(ConnectorError):
    """The system couldn't be reached, or didn't answer in time - it may pass, so it is retried"""


class TableDriftError(ConnectorValidationError):
    """The destination table no longer matches its contract - only a drop and a full reload fixes it"""


FIELDS = ("host", "port", "login", "password", "database")

# How a session names itself (Postgres application_name, ClickHouse client_name, Kafka client.id)
# when no session_label is given, e.g. make connections. The project's name - code, not config.
APP_NAME = "dataflow"


@dataclass(frozen=True)
class ConnParams:
    """
    Connection details, resolved by the orchestrator (e.g. from an Airflow Connection).
    Every value comes from include/configs/_shared/connections.yml - connectors read the ones
    they need with require(), never with a default of their own.
    """
    host: Optional[str] = None
    port: Optional[int] = None
    login: Optional[str] = None
    password: Optional[str] = field(default=None, repr=False)
    database: Optional[str] = None
    extra: Dict[str, Any] = field(default_factory=dict)
    conn_id: Optional[str] = None  # For messages
    # Who is connecting - set per task by the orchestrator (adapters/airflow.py: the dag_id and
    # task), not connection config. Shown in the database's session views and query logs.
    session_label: Optional[str] = None

    def label(self, max_bytes: Optional[int] = None) -> str:
        """session_label (else APP_NAME), cut from the front to max_bytes so the task name survives"""
        label = self.session_label or APP_NAME
        if max_bytes is not None and len(label.encode()) > max_bytes:
            label = "~" + label.encode()[-(max_bytes - 1):].decode(errors="ignore")
        return label

    def require(self, name: str) -> Any:
        """A field (host, port, ...) or setting (extra) the connector can't work without - missing fails loudly"""
        value = getattr(self, name) if name in FIELDS else self.extra.get(name)
        if value is None or value == "":
            raise ConnectorValidationError(f"connection {self.conn_id or '(unnamed)'} has no {name} - set it in "
                                           "include/configs/_shared/connections.yml")
        return value


@dataclass(frozen=True)
class Endpoint:
    """Where to read from / write to - built from a table spec's source or sink block"""
    database: Optional[str]
    schema: Optional[str]
    table: str
    query: Optional[str] = None  # SQL text (already read from include/sql/), replaces `table` for reads
    options: Dict[str, Any] = field(default_factory=dict)  # source_options / destination_options
    # Upsert sinks: overwrite an existing row only when the incoming value of this (destination)
    # column is >= the stored one, or either is NULL - a re-read never puts an older copy back.
    # The runner sets it to the incremental_key; None = plain upsert.
    version_column: Optional[str] = None

    def require_option(self, name: str, connector: str) -> Any:
        """
        A source option the connector can't work without - set in the pipeline config's
        source_options, never defaulted here. include/loaders/config.py (SOURCE_OPTION_RULES)
        rejects a config without it; this is the backstop for connectors used outside it.
        """
        value = self.options.get(name)
        if value is None or value == "":
            raise ConnectorValidationError(
                f"{connector} {self.table or '(query)'!r}: source_options.{name} is required - "
                "set it in the pipeline config")
        return value


def require_database(endpoint: Endpoint, connector: str, side: str) -> str:
    """
    The pipeline's database - named in its config (source/destination.database), never the
    connection's by default. include/loaders/config.py rejects a config without one; this is the
    backstop for connectors used outside it.
    """
    if not endpoint.database:
        raise ConnectorValidationError(f"{connector} {side} {endpoint.table or '(query)'!r} names no database - "
                                       f"set {side}.database in the pipeline config")
    return endpoint.database


def newer_or_same(stored: str, incoming: str) -> str:
    """SQL condition for version_column: overwrite unless the incoming row is older (NULL → overwrite)"""
    return f"({stored} IS NULL OR {incoming} IS NULL OR {incoming} >= {stored})"


def check_version_column(endpoint: "Endpoint", columns: List[str], mode: str) -> Optional[str]:
    """The endpoint's version_column for an upsert (None otherwise) - must be a destination column"""
    if mode != "upsert" or not endpoint.version_column:
        return None
    if endpoint.version_column not in columns:
        raise ConnectorValidationError(
            f"version column {endpoint.version_column!r} is not a destination column: {columns}")
    return endpoint.version_column


@dataclass(frozen=True)
class TableLayout:
    """
    A table's columns and key, as the destination database spells them - read back from the
    database for the existing table, and put in the same spelling for the contract, so the
    two compare as plain strings (see each sink's table_layout()).
    """
    columns: Dict[str, str]  # Column name → type
    key: Optional[Tuple[str, ...]] = None  # None = this sink has no key to compare (BigQuery)
    key_label: str = "primary key"  # What the key is called in this sink (ClickHouse: ORDER BY)


def check_drift(target: str, table: TableLayout, contract: TableLayout) -> None:
    """
    Fail when an existing destination table no longer matches its contract. Contracts are
    forward-compatible only: a new column is fine (the sink adds it after this check), but a
    column whose type changed, a column the contract no longer has (renamed or removed) and a
    changed key all raise TableDriftError. Nothing is ever retyped or dropped here: the fix is a
    drop and a full reload, by hand. Nullability isn't compared - added columns are always nullable.
    """
    problems = [
        f"column {name!r} is {table.columns[name]} in the table, {expected} in the contract"
        for name, expected in contract.columns.items()
        if name in table.columns and table.columns[name] != expected
    ]
    extra = [name for name in table.columns if name not in contract.columns]
    if extra:
        problems.append(f"the table has columns the contract doesn't (renamed or removed): {extra}")
    if contract.key is not None and table.key != contract.key:
        problems.append(f"{contract.key_label} is {list(table.key or ())} in the table, "
                        f"{list(contract.key)} in the config")
    if problems:
        raise TableDriftError(
            f"{target} no longer matches its contract:\n  - " + "\n  - ".join(problems) + "\n"
            "Tables only gain columns - a changed type or key, or a renamed or removed column, is never applied "
            "to an existing table. To take the change: drop the table, delete its watermark, and rerun (a full "
            "reload). Otherwise put the contract back.",
            side="destination",
        )


@dataclass(frozen=True)
class ReadRequest:
    endpoint: Endpoint
    columns: List[SourceColumn]
    batch_size: int  # The table's batch_size from the pipeline config
    incremental_key: Optional[str] = None  # Source column name
    last_value: Any = None  # None = full read
    inclusive: bool = True  # >= (safe with upserts) vs > (append)
    api_endpoint: Optional[str] = None  # API contracts' source.endpoint - API sources check it against the stream


class SourceConnector(ABC):
    def __init__(self, conn: ConnParams):
        self.conn = conn

    @abstractmethod
    def read(self, request: ReadRequest) -> Iterator[List[Row]]:
        """Yield batches of rows keyed by source column name"""

    def commit(self) -> None:  # noqa: B027 - optional hook, no-op by default
        """
        Called once, only after the sink finalized successfully. Sources that track
        their own position (Kafka consumer-group offsets) acknowledge it here, so a
        failed run re-reads instead of skipping data. Watermark-based sources don't need it.
        """

    def close(self) -> None:  # noqa: B027 - optional hook, no-op by default
        """Release resources - must be idempotent"""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class SinkConnector(ABC):
    def __init__(self, conn: ConnParams):
        self.conn = conn

    @abstractmethod
    def prepare(self, endpoint: Endpoint, schema: TableSchema, mode: WriteMode, primary_key: List[str]) -> None:
        """Create/evolve the destination table and set up the write (e.g. a staging table for replace)"""

    @abstractmethod
    def write(self, rows: List[Row]) -> int:
        """Write one batch keyed by target column name; return rows written"""

    @abstractmethod
    def finalize(self, success: bool) -> None:
        """Publish (replace: swap staging in) or clean up after a failure"""

    def one_row_per_key(self, mode: WriteMode, primary_key: List[str]) -> bool:
        """
        Whether this sink's table holds one row per primary_key value in this mode - then the
        runner fails a batch that repeats a key (include/sync/keys.py). Each sink answers for
        itself: a PRIMARY KEY constraint (Postgres, MySQL) or a de-duplicating engine (ClickHouse
        upsert) says yes; append-only tables (BigQuery) and compacted topics (Kafka) keep versions.
        """
        return False

    def count_synced(self, sync_at: Any) -> Optional[int]:
        """
        After an upsert run: the rows in the table that carry this run's _sync_at - fewer than
        the run wrote means rows collapsed into one another (a key repeated across batches).
        None = this sink can't count them; the runner then skips the check.
        """
        return None

    def drop_table(self, endpoint: Endpoint, dry_run: bool) -> bool:
        """
        Drop the destination table and its leftover staging tables - the full reload after drift
        or a key change (make reset-table). True if the table existed; dry_run only checks.
        Sinks without a table to drop (Kafka topics, S3 prefixes) refuse: clear those by hand.
        """
        raise ConnectorValidationError(f"{type(self).__name__} has no table to drop - clear the destination by hand")

    def close(self) -> None:  # noqa: B027 - optional hook, no-op by default
        """Release resources - must be idempotent"""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False
