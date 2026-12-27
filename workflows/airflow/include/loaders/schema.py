# include/loaders/schema.py
"""
Loads source contracts from include/schemas/ and turns them into a sink's table layout.

A schema file is a reusable SOURCE contract - what the data is, independent of
any destination. The same file serves every pipeline that reads that table:

    _meta:                        # REQUIRED - the contract's identity, all four keys required
      version: "1.1"              # MAJOR.MINOR[.PATCH], quoted (unquoted 1.10 would read as the number 1.1)
      created: "2025-05-17"       # YYYY-MM-DD
      owner: "Team or person"     # who answers for this contract
      description: "..."
    source:
      type: mysql                 # column-type dialect - a source in TYPE_MAPS (mysql | postgres | jira_api ...)
      endpoint: /rest/api/3/...   # API contracts (type *_api) only, and REQUIRED there: the HTTP path the
                                  # contract describes, relative to the connection host. The connector checks
                                  # it against the stream it reads, so a contract can't feed the wrong stream.
      database: amt               # informational
      table: accounts             # informational
      primary_key: [id]           # the SOURCE table's key, in order (composite: [tenant_id, id]) - active
                                  # column names; its columns are NOT NULL. Describes the source only: the
                                  # destination's key is the pipeline config's per-table primary_key.
      columns:
        <column>:
          type: varchar(255)      # REQUIRED - in the source's own type system
          nullable: true          # default true
          active: true            # false = not synced
          source_path: fields.a.b # APIs/files/messages - dotted path into the raw record
          description: ...

Destination types come from include/mappers/type_mapper.py (one table per source →
destination pair, e.g. MYSQL_TO_CLICKHOUSE), destination column names from the pipeline's column_naming,
and every destination gets a _sync_at column filled by the runner. Unknown keys
and unmappable types fail the load - the contract is explicit, nothing is inferred.
"""

import re
from dataclasses import dataclass
from datetime import date
from functools import lru_cache, partial
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from include.loaders.validation import check_keys, read_yaml
from include.mappers import type_mapper as mapper

SYNC_AT_COLUMN = "_sync_at"  # The one auto_generated column the runner fills

TOP_KEYS = {"_meta", "source"}
META_KEYS = {"version", "created", "owner", "description"}  # all required
META_VERSION = re.compile(r"\d+\.\d+(\.\d+)?")
SOURCE_KEYS = {"type", "endpoint", "database", "table", "primary_key", "columns", "description"}
API_TYPE_SUFFIX = "_api"  # jira_api, ccs_api ... - API contracts, which must name their endpoint
COLUMN_KEYS = {"type", "nullable", "active", "source_path", "description"}
BOOLEAN_COLUMN_KEYS = ("nullable", "active")
COLUMN_NAMINGS = {"source", "snake_case"}


class SchemaError(ValueError):
    """Raised when a schema file is missing, malformed or can't be mapped to the sink"""


_check_keys = partial(check_keys, error=SchemaError)  # (data, required, allowed, where)


@dataclass(frozen=True)
class SourceColumn:
    name: str
    target: str
    type: Optional[str] = None
    source_path: Optional[str] = None
    primary_key: bool = False
    nullable: bool = True


@dataclass(frozen=True)
class TargetColumn:
    name: str
    type: str
    nullable: bool = True
    primary_key: bool = False
    auto_generated: bool = False


@dataclass(frozen=True)
class Contract:
    dialect: str
    columns: List[SourceColumn]  # Active columns; target = source name
    endpoint: Optional[str] = None  # API contracts: the HTTP path they describe
    primary_key: Tuple[str, ...] = ()  # Source column names, in order; empty = no key


@dataclass(frozen=True)
class TableSchema:
    source_columns: List[SourceColumn]
    target_columns: List[TargetColumn]
    # The destination table's key (the pipeline config's primary_key), as contract column names
    # in order - use target_primary_key for the sink. Not the contract's source.primary_key.
    primary_key: Tuple[str, ...] = ()
    dialect: Optional[str] = None  # The contract's source.type - transforms use it to check column types
    endpoint: Optional[str] = None  # API contracts: the HTTP path - API sources check it against the stream

    @property
    def target_primary_key(self) -> List[str]:
        """The destination table's key as destination column names"""
        return [self.source_column(k).target for k in self.primary_key]

    def source_column(self, name: str) -> SourceColumn:
        for col in self.source_columns:
            if col.name == name:
                return col
        available = [c.name for c in self.source_columns]
        raise SchemaError(f"'{name}' is not an active source column. Available: {available}")


def load_contract(path: Path) -> Contract:
    """Parse and validate one source contract (no sink involved)"""
    return _load_contract(Path(path).resolve())


def load_schema(path: Path, sink_connector: str, column_naming: str = "source", *,
                primary_key: Optional[Sequence[str]]) -> TableSchema:
    """
    Contract + sink + the destination table's key → source columns (with their target names)
    and the sink's target columns. primary_key: contract column names, None or [] for no key -
    the pipeline config's, which may differ from the contract's source.primary_key.
    """
    return _load_schema(Path(path).resolve(), sink_connector, column_naming, tuple(primary_key or ()))


# ============================================================================
# INTERNALS - load (cached) → _validate_schema → _build_contract / _build_mappings
# ============================================================================

@lru_cache(maxsize=256)
def _load_contract(path: Path) -> Contract:
    if not path.exists():
        raise SchemaError(f"Schema file not found: {path}")
    data = read_yaml(path, SchemaError)
    _validate_schema(data, path)
    return _build_contract(data["source"])


@lru_cache(maxsize=256)
def _load_schema(path: Path, sink_connector: str, column_naming: str, primary_key: Tuple[str, ...]) -> TableSchema:
    if column_naming not in COLUMN_NAMINGS:
        raise SchemaError(f"column_naming must be one of {sorted(COLUMN_NAMINGS)}, got {column_naming!r}")
    contract = _load_contract(path)
    if len(set(primary_key)) != len(primary_key) or not all(isinstance(k, str) and k for k in primary_key):
        raise SchemaError(f"primary_key must be a list of distinct column names, e.g. [id], got {list(primary_key)}")
    active = {c.name for c in contract.columns}
    missing = [k for k in primary_key if k not in active]
    if missing:
        raise SchemaError(f"primary_key {missing} must be active columns of {path}. Available: {sorted(active)}")
    source_cols, target_cols = _build_mappings(contract, sink_connector, column_naming, primary_key, path)
    return TableSchema(source_columns=source_cols, target_columns=target_cols, primary_key=primary_key,
                       dialect=contract.dialect, endpoint=contract.endpoint)


def _validate_schema(data: Dict[str, Any], path: Path) -> None:
    """
    Every rule of a contract file - raises SchemaError on the first broken one, so
    _build_contract can trust what it reads. Nothing about any destination here.
    """
    if "targets" in data:
        raise SchemaError(f"{path}: 'targets' is not part of a source contract - "
                          "destination types come from include/mappers/type_mapper.py")
    _check_keys(data, TOP_KEYS, TOP_KEYS, f"{path}")
    _validate_meta(data["_meta"], path)
    source = data.get("source")
    if not isinstance(source, dict):
        raise SchemaError(f"{path}: 'source' is required")
    _check_keys(source, (), SOURCE_KEYS, f"{path} source")

    dialect = str(source.get("type") or "").lower()
    if dialect not in mapper.SOURCES:
        raise SchemaError(f"{path}: source.type {source.get('type')!r} has no type tables - add "
                          f"{dialect.upper() or '<SOURCE>'}_TO_<DESTINATION> to {mapper.FILE} "
                          f"(sources with tables: {mapper.SOURCES})")

    endpoint = source.get("endpoint")
    if dialect.endswith(API_TYPE_SUFFIX):
        if not isinstance(endpoint, str) or not endpoint.startswith("/"):
            raise SchemaError(f"{path}: source.endpoint is required for {dialect} contracts - the HTTP path "
                              f"they describe, starting with '/' (e.g. /rest/api/3/search/jql), got {endpoint!r}")
    elif endpoint is not None:
        raise SchemaError(f"{path}: source.endpoint is only for API contracts (type *{API_TYPE_SUFFIX}), "
                          f"not {dialect}")

    columns = source.get("columns")
    if not isinstance(columns, dict) or not columns:
        raise SchemaError(f"{path}: source.columns must be a non-empty mapping")

    key = source.get("primary_key")
    if key is None:
        key = []
    if not isinstance(key, list) or not all(isinstance(k, str) and k for k in key) or len(set(key)) != len(key):
        raise SchemaError(f"{path}: source.primary_key must be a list of distinct column names, e.g. [id], "
                          f"got {key!r}")

    # Every column is checked and every problem reported at once - not one per run
    active, errors = set(), []
    for name, spec in columns.items():
        try:
            _validate_column(name, spec)
        except SchemaError as e:
            errors.append(str(e))
            continue
        if (spec or {}).get("active", True):
            active.add(str(name))
    if errors:
        raise SchemaError(f"{path}: {len(errors)} invalid column(s):\n  - " + "\n  - ".join(errors))

    if not active:
        raise SchemaError(f"{path}: no active source columns")
    missing = [k for k in key if k not in active]
    if missing:
        raise SchemaError(f"{path}: source.primary_key {missing} must be active columns in source.columns")


def _validate_meta(meta: Any, path: Path) -> None:
    """_meta: version, created, owner, description - all required; every problem reported at once"""
    if not isinstance(meta, dict):
        raise SchemaError(f"{path}: _meta must be a mapping with {sorted(META_KEYS)}, got {meta!r}")
    _check_keys(meta, META_KEYS, META_KEYS, f"{path} _meta")

    errors = []
    version = meta["version"]
    if not isinstance(version, str) or not META_VERSION.fullmatch(version):
        errors.append(f"version must be a quoted MAJOR.MINOR[.PATCH] string, e.g. \"1.1\", got {version!r}")
    created = meta["created"]
    if not isinstance(created, date):  # Unquoted 2025-05-17 already reads as a date
        try:
            date.fromisoformat(str(created))
        except ValueError:
            errors.append(f"created must be a YYYY-MM-DD date, got {created!r}")
    for key in ("owner", "description"):
        if not isinstance(meta[key], str) or not meta[key].strip():
            errors.append(f"{key} must be a non-empty string, got {meta[key]!r}")
    if errors:
        raise SchemaError(f"{path} _meta: " + "; ".join(errors))


def _validate_column(name: Any, spec: Any) -> None:
    where = f"source.columns.{name}"
    if spec is not None and not isinstance(spec, dict):
        raise SchemaError(f"{where}: must be a mapping, e.g. {{type: int}}, got {spec!r}")
    spec = spec or {}
    if "target" in spec:
        raise SchemaError(f"{where}: 'target' is not part of a source contract - "
                          "set column_naming in the pipeline config")
    if "primary_key" in spec:
        raise SchemaError(f"{where}: primary_key moved to the table - set source.primary_key: [{name}]")
    _check_keys(spec, (), COLUMN_KEYS, where)
    if not spec.get("type"):
        raise SchemaError(f"{where}: type is required")
    for flag in BOOLEAN_COLUMN_KEYS:  # "false" (quoted) is a truthy string - it would silently mean true
        if flag in spec and not isinstance(spec[flag], bool):
            raise SchemaError(f"{where}: {flag} must be true or false, got {spec[flag]!r}")


def _build_contract(source: Dict[str, Any]) -> Contract:
    """A validated source block → Contract (active columns only; key columns NOT NULL)"""
    key = tuple(source.get("primary_key") or ())
    columns = []
    for name, spec in source["columns"].items():
        spec = spec or {}
        if not spec.get("active", True):
            continue
        primary_key = str(name) in key
        columns.append(SourceColumn(
            name=str(name),
            target=str(name),
            type=str(spec["type"]).strip(),
            source_path=spec.get("source_path"),
            primary_key=primary_key,
            nullable=bool(spec.get("nullable", True)) and not primary_key,
        ))
    return Contract(dialect=str(source["type"]).lower(), columns=columns, endpoint=source.get("endpoint"),
                    primary_key=key)


def _build_mappings(contract: Contract, sink_connector: str, column_naming: str, primary_key: Tuple[str, ...],
                    path: Path) -> Tuple[List[SourceColumn], List[TargetColumn]]:
    """
    Contract → (source columns with their destination names, the destination's columns).
    Destination names from column_naming, types from include/mappers/type_mapper.py,
    plus the runner's _sync_at column. The destination key's columns are flagged primary_key
    and NOT NULL; the contract's own key columns stay NOT NULL (the source never sends null).
    """
    source_cols: List[SourceColumn] = []
    target_cols: List[TargetColumn] = []
    seen: Dict[str, str] = {}
    for col in contract.columns:
        target = _target_name(col.name, column_naming)
        if not target:
            raise SchemaError(f"{path}: column {col.name!r} has no letters or digits - "
                              f"its {column_naming} destination name would be empty")
        if target in seen or target == SYNC_AT_COLUMN:
            clash = seen.get(target, "the runner's _sync_at column")
            raise SchemaError(f"{path}: columns {col.name!r} and {clash!r} both map to {target!r}")
        seen[target] = col.name
        is_key = col.name in primary_key
        nullable = col.nullable and not is_key
        try:
            sink_type = mapper.map_type(contract.dialect, col.type, sink_connector, nullable, is_key)
        except mapper.MappingError as e:
            raise SchemaError(f"{path} column {col.name!r} → {sink_connector}: {e}") from e
        source_cols.append(SourceColumn(col.name, target, col.type, col.source_path, is_key, nullable))
        target_cols.append(TargetColumn(target, sink_type.type, sink_type.nullable, is_key))

    try:
        sync_type = mapper.sync_at_type(sink_connector)
    except mapper.MappingError as e:
        raise SchemaError(f"{path}: {e}") from e
    target_cols.append(TargetColumn(SYNC_AT_COLUMN, sync_type.type, nullable=True, auto_generated=True))
    return source_cols, target_cols


def _target_name(name: str, column_naming: str) -> str:
    """The one column_naming rule: contract column name → destination column name"""
    return snake_case(name) if column_naming == "snake_case" else name


def snake_case(name: str) -> str:
    """updatedAt → updated_at, parentAccountID → parent_account_id, already_snake → already_snake"""
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s)
    return re.sub(r"[^0-9a-zA-Z]+", "_", s).strip("_").lower()
