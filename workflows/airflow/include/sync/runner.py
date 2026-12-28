# include/sync/runner.py
"""
Runs one TableSpec (built and validated by include/loaders/config.py) end to end:

    schema  → load the source contract include/schemas/<schema_path>, map it onto the sink (include/mappers/type_mapper.py pair tables)
    state   → last watermark (none for replace mode / first run = full read)
    source  → stream batches keyed by source column names
    transform → the route's transforms: (include/transforms/) - hash/mask/filter, in order
    rename  → source column → target column, + _sync_at
    keys    → a sink with one row per key: no key twice in a batch (include/sync/keys.py)
    sink    → prepare (create/evolve table) → write per batch → finalize
    count   → upserts: the rows carrying this run's _sync_at = the rows written (keys.py)
    commit  → source.commit() (sources with their own position, e.g. Kafka offsets)
    state   → save the max incremental value seen, only after finalize succeeds

Orchestrator-agnostic: the caller passes get_conn(conn_id) → ConnParams.
"""

import logging
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterator, List, Optional

from include import transforms
from include.connectors import registry
from include.connectors.base import (
    ConnectorError,
    ConnParams,
    Endpoint,
    ReadRequest,
    SinkConnector,
    SourceConnector,
    TableDriftError,
)
from include.loaders.config import SCHEMAS_ROOT, SQL_ROOT, EndpointSpec, TableSpec
from include.loaders.schema import SYNC_AT_COLUMN, load_schema
from include.models import Row, TableSchema
from include.sync.keys import check_batch_keys, check_synced_count
from include.sync.state import StateStore, max_watermark

logger = logging.getLogger(__name__)

GetConn = Callable[[str], ConnParams]


@dataclass
class RunResult:
    state_key: str
    rows_read: int
    rows_written: int
    batches: int
    full_refresh: bool
    previous_watermark: Any
    new_watermark: Any
    seconds: float
    rows_dropped: int = 0  # Removed by transforms (e.g. filter_rows)
    sync_at: Optional[datetime] = None  # The _sync_at value every row of this run got

    def to_dict(self) -> Dict[str, Any]:
        """JSON-safe summary (Airflow XCom, logs)"""
        return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in asdict(self).items()}


def run(
    spec: TableSpec,
    get_conn: GetConn,
    state_store: Optional[StateStore],
    source: Optional[SourceConnector] = None,
    sink: Optional[SinkConnector] = None,
) -> RunResult:
    """
    source/sink can be injected (tests); otherwise they come from the registry.
    state_store may be None only for pipelines without incremental_key.
    """
    started = time.monotonic()
    schema = load_schema(SCHEMAS_ROOT / spec.schema_path, spec.sink.connector, spec.column_naming,
                         primary_key=spec.primary_key)
    incremental_key = spec.incremental_key
    mode = spec.write_mode
    # The key is the table's primary_key from the pipeline config; sinks get it in destination column names
    primary_key = schema.target_primary_key
    if mode == "upsert" and not primary_key:
        raise ValueError(f"{spec.state_key}: write_mode upsert needs a primary_key in {spec.config_file}")
    pipeline = transforms.build(spec.transforms, schema)  # Fail fast, before any connector opens

    if incremental_key:
        schema.source_column(incremental_key)  # Fail fast if it isn't an active column
        if state_store is None:
            raise ValueError(f"{spec.state_key}: incremental_key set but no state store")

    previous = None
    if incremental_key and mode != "replace":
        state = state_store.load(spec.state_key)
        previous = state.last_value if state else None
    full_refresh = previous is None
    logger.info(
        "Syncing %s (%s, mode=%s): %s%s",
        spec.state_key, spec.dag_id, mode,
        "full read" if full_refresh else f"{incremental_key} {'>=' if mode == 'upsert' else '>'} {previous!r}",
        f", transforms {pipeline.names}" if pipeline else "",
    )

    with on_side("source"):
        source = source or registry.source_class(spec.source.connector)(get_conn(spec.source.conn_id))
    with on_side("destination"):
        sink = sink or registry.sink_class(spec.sink.connector)(get_conn(spec.sink.conn_id))

    request = ReadRequest(
        endpoint=_endpoint(spec.source, spec.source_options, read=True),
        columns=schema.source_columns,
        batch_size=spec.batch_size,
        incremental_key=incremental_key,
        last_value=previous,
        inclusive=(mode == "upsert"),  # >= re-reads the boundary row; only safe when writes are idempotent
        api_endpoint=schema.endpoint,  # API sources check it against the stream before any request
    )

    rows_read = rows_written = rows_dropped = batches = 0
    watermark = previous
    sync_at = datetime.now(timezone.utc)  # One value per run: WHERE _sync_at = <run's value> finds its rows
    with source, sink:
        # Upserts never put an older copy back: the incremental_key is the version column
        version_column = schema.source_column(incremental_key).target if incremental_key and mode == "upsert" else None
        with on_side("destination"):
            try:
                sink.prepare(_endpoint(spec.sink, spec.sink_options, read=False, version_column=version_column),
                             schema, mode, primary_key)
            except TableDriftError as e:  # The sink names the table; the runner knows its watermark
                raise TableDriftError(f"{e}\n{_reload_hint(spec, incremental_key, mode)}", side="destination") from e
            unique_key = primary_key if sink.one_row_per_key(mode, primary_key) else []
        try:
            for batch in read_on_side(source.read(request)):
                batches += 1
                rows_read += len(batch)
                if incremental_key:  # From the raw batch: rows a filter drops are still "seen"
                    watermark = max_watermark(batch, incremental_key, watermark)
                rows = pipeline.apply(batch)
                rows_dropped += len(batch) - len(rows)
                if rows:
                    target_rows = to_target_rows(rows, schema, sync_at)
                    check_batch_keys(target_rows, unique_key, spec.state_key, batches)
                    with on_side("destination"):
                        rows_written += sink.write(target_rows)
                logger.info("Batch %d: %d rows, %d kept (total read %d)", batches, len(batch), len(rows), rows_read)
        except BaseException:
            sink.finalize(success=False)
            raise
        with on_side("destination"):
            sink.finalize(success=True)
            if mode == "upsert" and unique_key and rows_written:  # Before the source commits: a failure re-reads
                check_synced_count(rows_written, sink.count_synced(sync_at), unique_key, spec.state_key)
        with on_side("source"):
            source.commit()  # e.g. Kafka offsets - only once the data is safely in the sink

    if incremental_key and mode != "replace" and rows_read and watermark != previous:
        state_store.save(spec.state_key, incremental_key, watermark, rows_read)

    result = RunResult(spec.state_key, rows_read, rows_written, batches, full_refresh, previous, watermark,
                       round(time.monotonic() - started, 1), rows_dropped, sync_at)
    logger.info("Done: %s", result.to_dict())
    return result


@contextmanager
def on_side(side: str) -> Iterator[None]:
    """A connector error raised inside gets its side (source / destination), unless it named one"""
    try:
        yield
    except ConnectorError as e:
        if e.side is None:
            e.side = side
        raise


def read_on_side(batches: Iterator[List[Row]]) -> Iterator[List[Row]]:
    """source.read(), with its connector errors marked as the source's"""
    with on_side("source"):
        yield from batches


def to_target_rows(batch: List[Row], schema: TableSchema, sync_at: Optional[datetime] = None) -> List[Row]:
    """Rename source → target columns and fill _sync_at - the run's value (run passes it), else now"""
    has_sync_at = any(c.name == SYNC_AT_COLUMN and c.auto_generated for c in schema.target_columns)
    now = sync_at or datetime.now(timezone.utc)
    mapping = [(c.name, c.target) for c in schema.source_columns]
    out = []
    for row in batch:
        target_row = {target: row.get(source) for source, target in mapping}
        if has_sync_at:
            target_row[SYNC_AT_COLUMN] = now
        out.append(target_row)
    return out


def _endpoint(side: EndpointSpec, options: Dict[str, Any], read: bool,
              version_column: Optional[str] = None) -> Endpoint:
    query = None
    if read and side.query:
        query = (SQL_ROOT / side.query).read_text(encoding="utf-8").strip().rstrip(";")
    return Endpoint(
        database=side.database,
        schema=side.schema,
        table=side.table,
        query=query,
        options=dict(options or {}),
        version_column=version_column,
    )


def _reload_hint(spec: TableSpec, incremental_key: Optional[str], mode: str) -> str:
    """Which watermark a drifted table's reload has to delete - without it the reload starts past the old rows"""
    reset = f"make reset-table STATE_KEY={spec.state_key} shows the reset; add CONFIRM=yes to do it."
    if incremental_key and mode != "replace":
        return (f"Its watermark: the row state_key = '{spec.state_key}' of the sync-state table "
                f"(<metadata schema>.dataflow_sync_state). {reset}")
    return f"It has no watermark to delete (no incremental_key, or replace mode). {reset}"
