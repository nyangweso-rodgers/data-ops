# include/loaders/config.py
"""
Loads pipeline configs from YAML - orchestrator-agnostic (no Airflow imports).

Layout - one file per source system, one block per (source database → destination):
    include/configs/_shared/schedules.yml        - shared frequency tiers
    include/configs/<source system>.yml          - e.g. mysql.yml, postgres.yml
    include/configs/apis/<api>.yml               - API sources (jira, ccs, quotes ...)

    # include/configs/mysql.yml
    defaults: {...}                        # optional - merged into every table of every block in this file
    etl_db1_to_postgres:                   # block = pipeline; its key → DAGs etl_db1_to_postgres__<tier>
      description: ...                                        - optional
      source:      {connector, conn_id, database?, schema?}   - REQUIRED; connector = the file name (mysql)
      destination: {connector, conn_id, database?, schema?}   - REQUIRED
                   conn_id: in include/configs/_shared/connections.yml. database: REQUIRED for
                   mysql, postgres and clickhouse - never the connection's. schema: REQUIRED for
                   postgres (connections have none - one login serves every schema)
      defaults: {...}                                         - merged into every table; overrides the file's
      tables: [{name, schema_path, destination_table, frequency_tier, write_mode, batch_size,
                primary_key, enabled, ...}, ...]
    etl_db1_to_clickhouse:
      ...

Merge order, most specific wins: file defaults → block defaults → table. tags,
source_options and destination_options merge key-by-key; everything else
(transforms included) is replaced.

Block keys are lowercase, unique across all files, without "__". "defaults" is
reserved; other top-level keys starting with "_" are not blocks (YAML anchors).
schema_path is explicit per table (relative to include/schemas/) - never derived,
and not allowed in defaults. Folders starting with "_" are skipped (_shared).
Every table key is listed, with what it does, in TABLE_ALLOWED_KEYS below.
To tag a pipeline's DAGs by kind (ingestion, reverse_etl ...), use defaults.tags.

Output: one TableSpec (frozen dataclass) per enabled table - validated here, typed for
sync.run and the connectors. It keeps the connector-side names: destination → spec.sink,
destination_options → spec.sink_options. Across the Airflow boundary it travels as
spec.to_dict() / TableSpec.from_dict() (task arguments are JSON in the serialized DAG).

Isolation: load_pipelines() validates each block on its own - a broken block (or
an unreadable file) is reported in LoadResult.errors and every other block still
loads, so one bad config never takes down every DAG. load_table_specs() is the
strict version (raises on any error) for tests and CI.

group_by_dag() groups table specs into one DAG per (pipeline × frequency_tier) -
the Airflow equivalent of Dagster's one job per (group × tier).
"""

import logging
import re
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from include import transforms
from include.connectors import registry
from include.loaders import connections
from include.loaders.schema import COLUMN_NAMINGS, SCHEMA_DIALECTS, load_contract, load_schema
from include.loaders.validation import check_keys, read_yaml
from include.models import Contract, SchemaError, TableSchema

logger = logging.getLogger(__name__)

INCLUDE_ROOT = Path(__file__).resolve().parents[1]  # include/loaders/config.py → include/
CONFIG_ROOT = INCLUDE_ROOT / "configs"
SCHEMAS_ROOT = INCLUDE_ROOT / "schemas"
SQL_ROOT = INCLUDE_ROOT / "sql"
SCHEDULES_FILE = CONFIG_ROOT / "_shared" / "schedules.yml"

BLOCK_NAME = re.compile(r"[a-z][a-z0-9]*(_[a-z0-9]+)*")  # Becomes a DAG id prefix; no "__" (the tier separator)
SYSTEM_DIR = re.compile(r"[a-z][a-z0-9_]*")
APIS_DIR = "apis"  # API sources sit one level down: apis/<api>.yml (as schemas/apis/, connectors/apis/)
API_CONNECTOR_MODULE = "include.connectors.apis."  # Registry path prefix that makes a source an API
FILE_DEFAULTS_KEY = "defaults"  # Reserved top-level key: defaults for every block in the file

PIPELINE_REQUIRED_KEYS = {"source", "destination", "tables"}
PIPELINE_ALLOWED_KEYS = PIPELINE_REQUIRED_KEYS | {"description", "defaults"}

ENDPOINT_REQUIRED_KEYS = {"connector", "conn_id"}
ENDPOINT_ALLOWED_KEYS = ENDPOINT_REQUIRED_KEYS | {"database", "schema"}
# Endpoints that must name `database` - never the connection's by default
DATABASE_REQUIRED = {"clickhouse", "mysql", "postgres"}
# Endpoints that must name `schema` - connections have none. A plain lowercase name: it's also the
# session's search_path (connectors/postgres/client.py), set without quoting
SCHEMA_REQUIRED = {"postgres"}
PG_SCHEMA = re.compile(r"[a-z_][a-z0-9_]*")

TABLE_REQUIRED_KEYS = {
    "name",  # Source table, or API stream; also the task id
    "schema_path",  # Relative to include/schemas/, e.g. mysql/amt/accounts.yml - never derived
    "destination_table",
    "frequency_tier",
    "write_mode",
    "batch_size",  # Rows per read/write batch (for APIs, also the page size) - never defaulted
    # The destination table's key: contract column names, or null for none. Upsert key, NOT NULL,
    # the table's PRIMARY KEY - never taken from the contract's source.primary_key
    "primary_key",
    # true = a task (and its DAG); false = validated, but no task - a table's on/off switch. When
    # every table of a (pipeline × tier) is off, that DAG isn't created
    "enabled",
}
TABLE_ALLOWED_KEYS = TABLE_REQUIRED_KEYS | {
    "query",  # Relative to include/sql/ - read this instead of `name`
    "state_key",  # Override to keep an existing incremental state
    "incremental_key",  # Contract (source) column name
    "column_naming",  # Destination column names: source (as in the contract) | snake_case
    "transforms",  # In-flight, per route - include/transforms/ (a list: replaces defaults, never merged)
    "tags",
    "source_options",
    "destination_options",
}
PER_TABLE_ONLY_KEYS = {"name", "schema_path", "destination_table", "query", "state_key", "primary_key",
                       "enabled"}
DEFAULTS_ALLOWED_KEYS = TABLE_ALLOWED_KEYS - PER_TABLE_ONLY_KEYS
MERGED_DICT_KEYS = {"tags", "source_options", "destination_options"}  # merged key-by-key, not replaced

WRITE_MODES = {"append", "upsert", "replace"}

# Connector-specific destination_options rules; connectors not listed are passed through.
# Required keys must be present on the table - null where the feature isn't used (partition_by: null).
SINK_OPTION_RULES = {
    "clickhouse": {
        "required": {"engine", "order_by", "partition_by"},
        "allowed": {"engine", "order_by", "partition_by", "primary_key", "ttl", "settings"},
    },
    "bigquery": {"required": {"partition_by", "cluster_by"}, "allowed": {"partition_by", "cluster_by"}},
    "postgres": {"required": {"partition_by"}, "allowed": {"partition_by"}},
    "mysql": {"required": {"partition_by"}, "allowed": {"partition_by"}},
    "s3": {"required": {"format"}, "allowed": {"format", "compression"}},
    "kafka": {"required": set(), "allowed": set()},
}
# The table's shape: set on each table, never in file or block defaults - one table's engine or
# partitioning silently applied to another is how a wrong table gets created
PER_TABLE_DESTINATION_OPTIONS = {"engine", "order_by", "partition_by", "cluster_by"}
# Sinks that take partition_by: null only, until they can create partitioned tables
SINKS_WITHOUT_PARTITIONING = {"postgres", "mysql"}

# Connector-specific source_options rules; connectors not listed are passed through. Every
# value a source needs is required here - the connectors default nothing. by_stream: what one
# API stream (the table's `name`) needs on top, e.g. only Jira issues read lookback_minutes.
SOURCE_OPTION_RULES = {
    "ccs": {"required": {"window_hours", "lookback_minutes"},
            "allowed": {"window_hours", "lookback_minutes", "start_date"}},  # start_date: until the first watermark
    "jira": {"required": set(), "by_stream": {"issues": {"lookback_minutes"}},
             "allowed": {"lookback_minutes", "project_keys"}},  # project_keys: or the connection's
    "quotes": {"required": {"count"}, "allowed": {"count"}},
    "restcountries": {"required": set(), "allowed": set()},  # Pages by batch_size; nothing else to set
    "worldbank": {"required": set(), "by_stream": {"indicator_values": {"indicators", "date"}},
                  "allowed": {"indicators", "date"}},
    "kafka": {"required": {"format", "start", "poll_timeout", "max_idle_polls"},
              # group_id: or the connection's group.id
              "allowed": {"format", "start", "poll_timeout", "max_idle_polls", "group_id"}},
    "s3": {"required": {"format"}, "allowed": {"format", "encoding", "delimiter"}},
}
# S3: the further options each file format reads
S3_FORMAT_OPTIONS = {"jsonl": {"encoding"}, "json": {"encoding"}, "csv": {"encoding", "delimiter"}, "parquet": set()}

# Sinks that can't (or shouldn't) do every write mode: files can't be updated, topics can't be
# emptied, and warehouses are append-only by design - a MERGE scans the target on every run.
# ClickHouse keeps upsert: it's a plain INSERT into a ReplacingMergeTree, merged in the background.
SINK_WRITE_MODES = {
    "s3": {"append", "replace"},
    "kafka": {"append", "upsert"},
    "bigquery": {"append", "replace"},
}
SINK_WRITE_MODE_HINTS = {
    "bigquery": "BigQuery is append-only - use append and pick the latest row per key at query time "
                "(ROW_NUMBER() OVER (PARTITION BY <key> ORDER BY <version> DESC, _sync_at DESC) = 1)",
}

# Sources that track their own position (consumer-group offsets) instead of a watermark
SOURCES_WITHOUT_INCREMENTAL_KEY = {"kafka"}


class PipelineConfigError(ValueError):
    """Raised when a pipeline config is invalid - fails DAG parsing loudly"""


def _check_keys(data: Any, required, allowed, where: str) -> None:
    check_keys(data, required, allowed, where=where, error=PipelineConfigError)


_read_yaml = partial(read_yaml, error=PipelineConfigError)


def load_frequency_tiers() -> Tuple[str, Dict[str, Dict[str, Any]]]:
    """Return (timezone, {tier_name: {cron, timeout_seconds, description}})"""
    data = _read_yaml(SCHEDULES_FILE)
    timezone = data.get("timezone")
    tiers = data.get("tiers") or {}

    if not timezone:
        raise PipelineConfigError(f"{SCHEDULES_FILE}: 'timezone' is required")
    if not tiers:
        raise PipelineConfigError(f"{SCHEDULES_FILE}: 'tiers' is empty")

    return timezone, tiers


@dataclass(frozen=True)
class EndpointSpec:
    """One side of a table's route - the pipeline's source/destination block plus the table"""
    connector: str
    conn_id: str
    table: str  # Source table / API stream, or destination_table
    database: Optional[str] = None
    schema: Optional[str] = None
    query: Optional[str] = None  # Source only: relative to include/sql/, read instead of `table`


@dataclass(frozen=True)
class TableSpec:
    """
    One table of one pipeline, merged (file defaults → block defaults → table) and validated -
    what the loader returns and sync.run() runs. Built only by _load_block, after every check
    passed, so its fields can be trusted. Crosses the Airflow boundary as to_dict() / from_dict()
    (task arguments are stored as JSON in the serialized DAG).
    """
    name: str  # Source table / API stream - as in the config
    pipeline: str  # Block name
    config_file: str  # Relative to include/configs/
    dag_id: str
    task_id: str
    state_key: str
    schema_path: str  # Relative to include/schemas/
    frequency_tier: str
    write_mode: str
    source: EndpointSpec
    sink: EndpointSpec  # The config's `destination`
    batch_size: int
    primary_key: Optional[List[str]]  # Contract column names; None = the destination table has no key
    description: Optional[str] = None
    incremental_key: Optional[str] = None  # Contract (source) column name
    column_naming: str = "source"
    transforms: List[Any] = field(default_factory=list)  # Raw entries - include/transforms parses them
    tags: Dict[str, Any] = field(default_factory=dict)
    source_options: Dict[str, Any] = field(default_factory=dict)
    sink_options: Dict[str, Any] = field(default_factory=dict)  # The config's `destination_options`

    def to_dict(self) -> Dict[str, Any]:
        """JSON-safe - for Airflow task arguments"""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TableSpec":
        """Inverse of to_dict() - unknown or missing fields raise TypeError"""
        return cls(**{**data, "source": EndpointSpec(**data["source"]), "sink": EndpointSpec(**data["sink"])})


@dataclass(frozen=True)
class DagSpec:
    """
    One DAG: the tables of one pipeline block on one frequency_tier (group_by_dag), with the
    tier's schedule resolved. Used at parse time only - it never crosses into a task.
    """
    dag_id: str  # <pipeline>__<frequency_tier>
    pipeline: str  # Block name
    config_file: str  # Relative to include/configs/
    frequency_tier: str
    timezone: str  # schedules.yml - the cron's timezone
    tables: List[TableSpec]
    description: Optional[str] = None  # The block's, else the tier's
    cron: Optional[str] = None  # None = manual only
    timeout_seconds: Optional[int] = None
    tags: List[str] = field(default_factory=list)


@dataclass
class LoadResult:
    specs: List[TableSpec] = field(default_factory=list)  # One merged, validated spec per active table
    errors: Dict[str, List[str]] = field(default_factory=dict)  # Pipeline (or file) key → messages


def load_pipelines(config_root: Optional[Path] = None) -> LoadResult:
    """
    Every block in include/configs/<source system>.yml (and apis/<api>.yml), each validated on its own.
    A broken block lands in errors under its name; a file that can't be read at all
    (bad YAML, wrong place) under its file key (see file_key). Everything else loads.
    """
    root = config_root or CONFIG_ROOT
    _, tiers = load_frequency_tiers()  # Shared by every pipeline - a broken schedules.yml still fails them all
    try:  # Likewise the connection registry - conn_ids and default schemas are read here, never a secret
        registered = connections.load_connections()
    except connections.ConnectionRegistryError as e:
        raise PipelineConfigError(str(e)) from e
    result = LoadResult()
    defined_in: Dict[str, str] = {}  # Block name → file
    state_owner: Dict[str, str] = {}  # state_key → block name

    def fail(key: str, message: str) -> None:
        logger.error("Pipeline config error [%s]: %s", key, message)
        result.errors.setdefault(key, []).append(message)

    for path in _pipeline_files(root):
        rel = path.relative_to(root)
        try:
            file_defaults, blocks = _read_pipeline_file(path, rel)
        except PipelineConfigError as e:
            fail(file_key(rel), str(e))
            continue

        for name, block in blocks.items():
            where = f"{rel.as_posix()} {name}"
            if not BLOCK_NAME.fullmatch(name):
                fail(file_key(rel), f"{where}: block names must be lowercase letters/digits joined by single "
                                    "underscores - they become DAG ids")
                continue
            if name in defined_in:
                fail(name, f"{where}: pipeline {name!r} is already defined in {defined_in[name]}")
                continue
            defined_in[name] = rel.as_posix()

            try:
                specs = _load_block(name, block, file_defaults, rel, tiers, registered, where)
                for s in specs:
                    if s.state_key in state_owner:
                        raise PipelineConfigError(
                            f"{where} table '{s.name}': state_key {s.state_key!r} is already used by "
                            f"pipeline {state_owner[s.state_key]!r}"
                        )
            except PipelineConfigError as e:
                fail(name, str(e))
                continue
            state_owner.update((s.state_key, name) for s in specs)
            result.specs.extend(specs)

    logger.info("Loaded %d table specs from %s (%d pipelines with errors)", len(result.specs), root, len(result.errors))
    return result


def load_table_specs(config_root: Optional[Path] = None) -> List[TableSpec]:
    """Strict load_pipelines() for tests and CI: any invalid block raises, listing every error"""
    result = load_pipelines(config_root)
    if result.errors:
        raise PipelineConfigError("\n".join(m for messages in result.errors.values() for m in messages))
    return result.specs


def file_key(rel: Path) -> str:
    """Error key for a whole file: mysql.yml → mysql, apis/jira.yml → apis__jira"""
    return re.sub(r"[^A-Za-z0-9_\-.]", "_", "__".join([*rel.parts[:-1], rel.stem]))


def group_by_dag(specs: List[TableSpec]) -> List[DagSpec]:
    """One DagSpec per (pipeline × frequency_tier), sorted by dag_id"""
    timezone, tiers = load_frequency_tiers()
    tables_by_dag: Dict[str, List[TableSpec]] = defaultdict(list)
    for spec in specs:
        tables_by_dag[spec.dag_id].append(spec)

    dags: List[DagSpec] = []
    for dag_id, tables in sorted(tables_by_dag.items()):
        first = tables[0]
        tier = tiers[first.frequency_tier]
        tags = {first.source.connector, first.sink.connector, first.frequency_tier}
        for t in tables:
            tags.update(f"{k}:{v}" for k, v in t.tags.items())

        dags.append(DagSpec(
            dag_id=dag_id,
            pipeline=first.pipeline,
            config_file=first.config_file,
            frequency_tier=first.frequency_tier,
            timezone=timezone,
            tables=tables,
            description=first.description or tier.get("description"),
            cron=tier.get("cron"),
            timeout_seconds=tier.get("timeout_seconds"),
            tags=sorted(tags),
        ))
    return dags


# ============================================================================
# INTERNALS
# ============================================================================

def _pipeline_files(root: Path) -> List[Path]:
    """Every .yml outside "_" folders - misplaced ones too, so _read_pipeline_file can report them"""
    return [p for p in sorted(root.rglob("*.yml"))
            if not any(part.startswith("_") for part in p.relative_to(root).parts)]


def _read_pipeline_file(path: Path, rel: Path) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """
    Check the file's place and name, return (file defaults, blocks). "defaults" is reserved;
    other keys starting with "_" are anchors, not blocks.
    """
    where = rel.as_posix()
    if not (len(rel.parts) == 1 or (len(rel.parts) == 2 and rel.parts[0] == APIS_DIR)):
        raise PipelineConfigError(
            f"{where}: pipeline files go in <source system>.yml (e.g. mysql.yml), "
            f"or {APIS_DIR}/<api>.yml for API sources (e.g. {APIS_DIR}/jira.yml)"
        )
    if not SYSTEM_DIR.fullmatch(rel.stem):
        raise PipelineConfigError(f"{where}: file name must be the source connector, lowercase - e.g. mysql.yml")

    data = _read_yaml(path)
    if not data:
        logger.debug("Skipping empty pipeline config %s", where)  # Scaffolding placeholder
    file_defaults = data.get(FILE_DEFAULTS_KEY) or {}
    _check_keys(file_defaults, set(), DEFAULTS_ALLOWED_KEYS, where=f"{where} {FILE_DEFAULTS_KEY}")
    _check_no_table_shape(file_defaults, f"{where} {FILE_DEFAULTS_KEY}")
    blocks = {str(k): v for k, v in data.items() if str(k) != FILE_DEFAULTS_KEY and not str(k).startswith("_")}
    return file_defaults, blocks


def _load_block(name: str, pipeline: Any, file_defaults: Dict[str, Any], rel: Path, tiers: Dict[str, Any],
                registered: Dict[str, connections.ConnectionSpec], where: str) -> List[TableSpec]:
    system = rel.stem  # The file name: mysql.yml, apis/jira.yml
    in_apis = len(rel.parts) == 2

    _check_keys(pipeline, PIPELINE_REQUIRED_KEYS, PIPELINE_ALLOWED_KEYS, where=where)
    for side, available in (("source", registry.SOURCES), ("destination", registry.SINKS)):
        _check_keys(pipeline[side] or {}, ENDPOINT_REQUIRED_KEYS, ENDPOINT_ALLOWED_KEYS, where=f"{where} {side}")
        if pipeline[side]["connector"] not in available:
            raise PipelineConfigError(
                f"{where} {side}: no {side} connector '{pipeline[side]['connector']}'. Available: {sorted(available)}"
            )
        conn = registered.get(pipeline[side]["conn_id"])
        if conn is None:
            raise PipelineConfigError(
                f"{where} {side}: conn_id {pipeline[side]['conn_id']!r} is not in the connection registry "
                f"({connections.CONNECTIONS_FILE.name}) - add it there. Registered: {sorted(registered)}"
            )
        if pipeline[side]["connector"] in DATABASE_REQUIRED and not pipeline[side].get("database"):
            raise PipelineConfigError(
                f"{where} {side}: a {pipeline[side]['connector']} endpoint must name its `database` - "
                "there is no fallback to the connection's"
            )
        if pipeline[side]["connector"] in SCHEMA_REQUIRED:
            schema = pipeline[side].get("schema")
            if not schema:
                raise PipelineConfigError(
                    f"{where} {side}: a {pipeline[side]['connector']} endpoint must name its `schema` - "
                    "connections have none, so one login serves every schema"
                )
            if not (isinstance(schema, str) and PG_SCHEMA.fullmatch(schema)):
                raise PipelineConfigError(f"{where} {side}: schema must be a plain lowercase name like public, "
                                          f"got {schema!r}")

    source_connector = pipeline["source"]["connector"]
    if source_connector != system:
        raise PipelineConfigError(
            f"{where}: source connector {source_connector!r} doesn't match the file name {rel.name} - "
            f"move this block to {source_connector}.yml"
        )
    is_api = registry.SOURCES[source_connector].startswith(API_CONNECTOR_MODULE)
    if is_api != in_apis:
        raise PipelineConfigError(
            f"{where}: {source_connector!r} is {'an API' if is_api else 'not an API'} source - its file goes in "
            + (f"{APIS_DIR}/{rel.name}" if is_api else rel.name)
        )

    block_defaults = pipeline.get("defaults") or {}
    _check_keys(block_defaults, set(), DEFAULTS_ALLOWED_KEYS, where=f"{where} defaults")
    _check_no_table_shape(block_defaults, f"{where} defaults")
    defaults = _merge(file_defaults, block_defaults)

    if not isinstance(pipeline["tables"], list) or not pipeline["tables"]:
        raise PipelineConfigError(f"{where}: tables must be a non-empty list")

    specs, disabled = [], []
    for table in pipeline["tables"]:
        merged = _merge(defaults, table)
        table_where = f"{where} table '{merged.get('name', '?')}'"
        _check_keys(merged, TABLE_REQUIRED_KEYS, TABLE_ALLOWED_KEYS, where=table_where)
        _check_table(merged, pipeline, tiers, table_where)

        spec = _build_spec(name, pipeline, merged, rel)
        if merged["enabled"]:
            specs.append(spec)
        else:
            disabled.append(spec)  # Validated and checked for clashes below, but no task

    everything = specs + disabled
    _check_unique(everything, key=lambda s: (s.dag_id, s.task_id), what="task")
    _check_unique(everything, key=lambda s: s.state_key, what="state_key")

    if disabled:
        logger.info("%s: disabled tables (no task): %s", where, [s.name for s in disabled])
    return specs


def _build_spec(pipeline_name: str, pipeline: Dict[str, Any], merged: Dict[str, Any], rel: Path) -> TableSpec:
    """A validated, merged table → TableSpec (config names → connector-side names: destination → sink)"""
    source = EndpointSpec(**pipeline["source"], table=merged["name"], query=merged.get("query"))
    sink = EndpointSpec(**pipeline["destination"], table=merged["destination_table"])
    return TableSpec(
        name=merged["name"],
        pipeline=pipeline_name,
        config_file=rel.as_posix(),
        dag_id=f"{pipeline_name}__{merged['frequency_tier']}",
        task_id=re.sub(r"[^A-Za-z0-9_\-.]", "_", merged["name"]),
        state_key=merged.get("state_key") or _derive_state_key(source, sink),
        schema_path=merged["schema_path"],
        frequency_tier=merged["frequency_tier"],
        write_mode=merged["write_mode"],
        source=source,
        sink=sink,
        description=pipeline.get("description"),
        incremental_key=merged.get("incremental_key"),
        column_naming=merged.get("column_naming") or "source",
        batch_size=merged["batch_size"],
        primary_key=list(merged["primary_key"]) if merged["primary_key"] is not None else None,
        transforms=list(merged.get("transforms") or []),
        tags=dict(merged.get("tags") or {}),
        source_options=dict(merged.get("source_options") or {}),
        sink_options=dict(merged.get("destination_options") or {}),
    )


def _merge(defaults: Dict[str, Any], table: Dict[str, Any]) -> Dict[str, Any]:
    merged = {**defaults, **table}
    for key in MERGED_DICT_KEYS:
        if isinstance(defaults.get(key), dict) and isinstance(table.get(key), dict):
            merged[key] = {**defaults[key], **table[key]}
    return merged


def _check_table(spec: Dict[str, Any], pipeline: Dict[str, Any], tiers: Dict[str, Any], where: str):
    if spec["frequency_tier"] not in tiers:
        raise PipelineConfigError(f"{where}: unknown frequency_tier '{spec['frequency_tier']}'. Available: {sorted(tiers)}")

    if not isinstance(spec["enabled"], bool):
        raise PipelineConfigError(f"{where}: enabled must be true or false, got {spec['enabled']!r}")

    batch_size = spec["batch_size"]
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size <= 0:
        raise PipelineConfigError(f"{where}: batch_size must be a whole number > 0, got {batch_size!r}")

    if spec["write_mode"] not in WRITE_MODES:
        raise PipelineConfigError(f"{where}: write_mode must be one of {sorted(WRITE_MODES)}, got {spec['write_mode']!r}")

    key = spec["primary_key"]
    if key is not None and (not isinstance(key, list) or not key or len(set(map(str, key))) != len(key)
                            or not all(isinstance(k, str) and k for k in key)):
        raise PipelineConfigError(f"{where}: primary_key must be a list of distinct contract column names, "
                                  f"e.g. [id], or null for no key - got {key!r}")
    if spec["write_mode"] == "upsert" and key is None:
        raise PipelineConfigError(f"{where}: write_mode upsert needs a primary_key - it's the key rows are "
                                  "replaced by")

    if spec.get("column_naming", "source") not in COLUMN_NAMINGS:
        raise PipelineConfigError(
            f"{where}: column_naming must be one of {sorted(COLUMN_NAMINGS)}, got {spec['column_naming']!r}"
        )

    try:
        entries = transforms.parse_entries(spec.get("transforms"))
    except transforms.TransformError as e:
        raise PipelineConfigError(f"{where}: transforms - {e}") from e
    for name, _ in entries:
        path = transforms.custom_module_path(name) if transforms.is_custom(name) else None
        if path and not path.exists():
            logger.warning("%s: custom transform %s not found at %s", where, name, path)

    _check_source_options(pipeline["source"]["connector"], spec["name"], spec.get("source_options") or {}, where)

    sink_connector = pipeline["destination"]["connector"]
    _check_relative_file(spec["schema_path"], SCHEMAS_ROOT, ".yml", "schema_path", where)
    schema = _check_against_contract(spec, pipeline["source"], sink_connector, where)
    if spec.get("query"):
        _check_relative_file(spec["query"], SQL_ROOT, ".sql", "query", where)

    allowed_modes = SINK_WRITE_MODES.get(sink_connector)
    if allowed_modes and spec["write_mode"] not in allowed_modes:
        raise PipelineConfigError(
            f"{where}: destination {sink_connector} supports write_mode {sorted(allowed_modes)}, "
            f"got {spec['write_mode']!r}"
            + (f" - {SINK_WRITE_MODE_HINTS[sink_connector]}" if sink_connector in SINK_WRITE_MODE_HINTS else "")
        )

    source_connector = pipeline["source"]["connector"]
    if source_connector in SOURCES_WITHOUT_INCREMENTAL_KEY and spec.get("incremental_key"):
        raise PipelineConfigError(
            f"{where}: {source_connector} sources track their own position - remove incremental_key"
        )

    rules = SINK_OPTION_RULES.get(sink_connector)
    if rules:
        options = spec.get("destination_options") or {}
        _check_keys(options, rules["required"], rules["allowed"],
                    where=f"{where} destination_options ({sink_connector})")
        if sink_connector == "clickhouse":
            _check_clickhouse_options(spec, options, schema, where)
        if sink_connector in SINKS_WITHOUT_PARTITIONING and options["partition_by"] is not None:
            raise PipelineConfigError(f"{where}: destination_options.partition_by must be null - {sink_connector} "
                                      "tables aren't partitioned yet")


def _check_no_table_shape(defaults: Dict[str, Any], where: str) -> None:
    shape = sorted(PER_TABLE_DESTINATION_OPTIONS & set(defaults.get("destination_options") or {}))
    if shape:
        raise PipelineConfigError(f"{where}: destination_options {', '.join(shape)} describe one table's shape - "
                                  "set them on each table, not in defaults")


def _check_source_options(connector: str, stream: str, options: Dict[str, Any], where: str) -> None:
    rules = SOURCE_OPTION_RULES.get(connector)
    if not rules:
        return
    required = rules["required"] | rules.get("by_stream", {}).get(stream, set())
    _check_keys(options, required, rules["allowed"], where=f"{where} source_options ({connector})")
    if connector == "s3":
        if options["format"] not in S3_FORMAT_OPTIONS:
            raise PipelineConfigError(f"{where}: source_options.format must be one of {sorted(S3_FORMAT_OPTIONS)}, "
                                      f"got {options['format']!r}")
        missing = sorted(S3_FORMAT_OPTIONS[options["format"]] - set(options))
        if missing:
            raise PipelineConfigError(f"{where}: s3 format {options['format']} needs source_options "
                                      f"{', '.join(missing)}")


def _check_clickhouse_options(spec: Dict[str, Any], options: Dict[str, Any], schema: Optional[TableSchema],
                              where: str):
    if not isinstance(options["order_by"], list) or not options["order_by"]:
        raise PipelineConfigError(f"{where}: destination_options.order_by must be a non-empty list")

    # ReplacingMergeTree(ver[, is_deleted]) only helps if updated rows are re-fetched, i.e.
    # the incremental cursor tracks the same column as the version column. destination_options
    # use destination names; incremental_key is a contract name - compare like for like, using
    # the name the schema mapper gave it (no contract yet → nothing to compare).
    match = re.search(r"ReplacingMergeTree\(\s*(\w+)\s*(?:,[^)]*)?\)", str(options["engine"]))
    incremental_key = spec.get("incremental_key")
    if match and incremental_key and schema:
        destination_key = schema.source_column(incremental_key).target
        if match.group(1) != destination_key:
            logger.warning(
                "%s: incremental_key '%s' (destination '%s') != ReplacingMergeTree version column '%s' - "
                "updated rows will never be re-synced",
                where, incremental_key, destination_key, match.group(1),
            )


def _check_against_contract(spec: Dict[str, Any], source: Dict[str, Any], sink_connector: str,
                            where: str) -> Optional[TableSchema]:
    """
    Everything sync.run would reject about the table's contract, caught at parse time so it
    shows as a config-error DAG instead of a failed run:
        the contract is valid and maps onto this destination (every type has a mapping)
        a Postgres contract describes the table read: its database.schema.table = the pipeline's
        source.database, source.schema and the table's name
        primary_key → active contract columns (a warning when it isn't the contract's source.primary_key)
        incremental_key → an active contract column
        transforms → their columns exist in the contract and fit (types, NOT NULL)
    A missing contract only warns (_check_relative_file) and is skipped here.
    Returns the mapped schema (None without a contract) for the destination-specific checks.
    """
    path = SCHEMAS_ROOT / spec["schema_path"]
    if not path.exists():
        return None
    try:
        schema = load_schema(path, sink_connector, spec.get("column_naming") or "source",
                             primary_key=spec["primary_key"])
        contract = load_contract(path)
        _check_contract_names(contract, source, spec["name"], spec["schema_path"])
        source_key = contract.primary_key
        if schema.primary_key and schema.primary_key != source_key:
            # A key the source doesn't guarantee unique: the destination keeps one row per key value
            logger.warning(
                "%s: primary_key %s is not the source's key %s (include/schemas/%s) - rows the source "
                "keeps apart can collapse into one, or fail the destination's PRIMARY KEY",
                where, list(schema.primary_key), list(source_key) or None, spec["schema_path"],
            )
        if spec.get("incremental_key"):
            schema.source_column(spec["incremental_key"])
    except SchemaError as e:
        raise PipelineConfigError(f"{where}: {e}") from e

    try:
        transforms.check(spec.get("transforms"), schema)
    except transforms.TransformError as e:
        raise PipelineConfigError(f"{where}: transforms - {e}") from e
    return schema


def _check_contract_names(contract: Contract, source: Dict[str, Any], table: str, schema_path: str) -> None:
    """A Postgres contract names database.schema.table - the pipeline must read that same table"""
    if contract.dialect not in SCHEMA_DIALECTS:
        return
    stated = (contract.database, contract.schema, contract.table)
    read = (source.get("database"), source.get("schema"), table)
    if stated != read:
        raise SchemaError(f"schemas/{schema_path} describes {'.'.join(map(str, stated))}, but this pipeline "
                          f"reads {'.'.join(map(str, read))} - wrong schema_path, or the contract's "
                          "database/schema/table is out of date")


def _check_relative_file(value: Any, root: Path, suffix: str, key: str, where: str):
    """
    Must be a path inside root. A missing file only warns - the task fails at
    run time - so one table without its file yet doesn't break every DAG.
    """
    if not isinstance(value, str) or not value.endswith(suffix):
        raise PipelineConfigError(f"{where}: {key} must be a {suffix} path relative to {root.name}/, got {value!r}")

    resolved = (root / value).resolve()
    if root.resolve() not in resolved.parents:
        raise PipelineConfigError(f"{where}: {key} '{value}' must stay inside {root.name}/")

    if not resolved.exists():
        logger.warning("%s: %s/%s not found", where, root.name, value)


def _derive_state_key(source: EndpointSpec, sink: EndpointSpec) -> str:
    def endpoint(e: EndpointSpec) -> str:
        return ".".join(str(p) for p in (e.connector, e.database, e.schema, e.table) if p)
    return f"{endpoint(source)}__to__{endpoint(sink)}"


def _check_unique(specs: List[TableSpec], key, what: str):
    seen = set()
    for spec in specs:
        k = key(spec)
        if k in seen:
            raise PipelineConfigError(f"Duplicate {what} {k!r} (pipeline {spec.pipeline})")
        seen.add(k)
