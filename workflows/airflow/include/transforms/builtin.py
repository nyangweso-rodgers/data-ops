# include/transforms/builtin.py
"""
Built-in transforms. Each one:
    check(options)                 - schema-free validation of the options
    check_schema(options, schema)  - the options against the contract (columns exist, types fit)
    build(options, schema)         - both checks, then rows → rows; may need run-time
                                     resources (e.g. the hash salt env var)

The config loader runs check + check_schema at DAG parse time; only build needs
the worker's environment.

Built-ins never change a column's type, so the destination DDL from the mapper
still holds after them.
"""

import hashlib
import hmac
import os
from dataclasses import dataclass
from typing import Any, Callable, Dict, List

from include.connectors.base import Row
from include.loaders.schema import TableSchema
from include.mappers import type_mapper as mapper
from include.transforms.errors import TransformError

Apply = Callable[[List[Row]], List[Row]]

DEFAULT_SALT_ENV = "PII_HASH_SALT"
HASH_LENGTH = 64  # HMAC-SHA256 hex digest


@dataclass(frozen=True)
class Builtin:
    required: frozenset
    allowed: frozenset
    check_values: Callable[[Dict[str, Any]], None]
    check_contract: Callable[[Dict[str, Any], TableSchema], None]
    build_apply: Callable[[Dict[str, Any]], Apply]

    def check(self, name: str, options: Dict[str, Any]) -> None:
        missing = self.required - options.keys()
        unknown = options.keys() - self.allowed
        if missing:
            raise TransformError(f"{name}: missing options {sorted(missing)}")
        if unknown:
            raise TransformError(f"{name}: unknown options {sorted(unknown)}. Allowed: {sorted(self.allowed)}")
        try:
            self.check_values(options)
        except TransformError as e:
            raise TransformError(f"{name}: {e}") from e

    def check_schema(self, name: str, options: Dict[str, Any], schema: TableSchema) -> None:
        self.check(name, options)
        try:
            self.check_contract(options, schema)
        except TransformError as e:
            raise TransformError(f"{name}: {e}") from e

    def build(self, name: str, options: Dict[str, Any], schema: TableSchema) -> Apply:
        self.check_schema(name, options, schema)
        try:
            return self.build_apply(options)
        except TransformError as e:
            raise TransformError(f"{name}: {e}") from e


# ============================================================================
# HELPERS
# ============================================================================

def _check_columns(options: Dict[str, Any]) -> None:
    columns = options.get("columns")
    if not isinstance(columns, list) or not columns or not all(isinstance(c, str) for c in columns):
        raise TransformError("columns must be a non-empty list of contract column names")
    if len(set(columns)) != len(columns):
        raise TransformError(f"columns has duplicates: {columns}")


def _contract_column(schema: TableSchema, name: str):
    try:
        return schema.source_column(name)
    except ValueError as e:
        raise TransformError(str(e)) from e


def _require_string(schema: TableSchema, name: str, min_length: int = 0) -> None:
    """The output is a string - the contract column must be one too, long enough to hold it"""
    col = _contract_column(schema, name)
    if not schema.dialect:
        raise TransformError("the schema has no dialect - load it with include.loaders.schema.load_schema")
    is_string, length = mapper.string_length(schema.dialect, col.type)
    if not is_string:
        raise TransformError(f"column {name!r} is {col.type} - only string columns can be rewritten "
                             "(the destination type comes from the contract)")
    if min_length and length and length < min_length:
        raise TransformError(f"column {name!r} is {col.type} - too short for a {min_length}-character value")


# ============================================================================
# hash_columns - keyed HMAC-SHA256, deterministic (joins still work), salt from env
# ============================================================================

def _hash_check(options: Dict[str, Any]) -> None:
    _check_columns(options)
    if not isinstance(options.get("salt_env", DEFAULT_SALT_ENV), str):
        raise TransformError("salt_env must be an environment variable name")


def _hash_schema(options: Dict[str, Any], schema: TableSchema) -> None:
    for name in options["columns"]:
        _require_string(schema, name, HASH_LENGTH)


def _hash_build(options: Dict[str, Any]) -> Apply:
    columns = options["columns"]
    env = options.get("salt_env", DEFAULT_SALT_ENV)  # Read at run time only - parsing never needs the salt
    salt = os.environ.get(env)
    if not salt:
        raise TransformError(f"environment variable {env} is not set - refusing to write unsalted hashes")
    key = salt.encode("utf-8")

    def apply(rows: List[Row]) -> List[Row]:
        for row in rows:
            for name in columns:
                value = row.get(name)
                if value is not None:
                    row[name] = hmac.new(key, str(value).encode("utf-8"), hashlib.sha256).hexdigest()
        return rows
    return apply


# ============================================================================
# mask_columns - keep the last N characters, same length (e.g. ******5678)
# ============================================================================

def _mask_check(options: Dict[str, Any]) -> None:
    _check_columns(options)
    keep_last = options["keep_last"]
    if not isinstance(keep_last, int) or isinstance(keep_last, bool) or keep_last < 0:
        raise TransformError(f"keep_last must be a non-negative integer, got {keep_last!r}")
    char = options["char"]
    if not isinstance(char, str) or len(char) != 1:
        raise TransformError(f"char must be a single character, got {char!r}")


def _mask_schema(options: Dict[str, Any], schema: TableSchema) -> None:
    for name in options["columns"]:
        _require_string(schema, name)


def _mask_build(options: Dict[str, Any]) -> Apply:
    columns = options["columns"]
    keep_last = options["keep_last"]
    char = options["char"]

    def mask(value: str) -> str:
        if len(value) <= keep_last:  # Too short to reveal anything safely
            return char * len(value)
        return char * (len(value) - keep_last) + (value[-keep_last:] if keep_last else "")

    def apply(rows: List[Row]) -> List[Row]:
        for row in rows:
            for name in columns:
                value = row.get(name)
                if value is not None:
                    row[name] = mask(str(value))
        return rows
    return apply


# ============================================================================
# nullify_columns - drop the value, keep the column
# ============================================================================

def _nullify_schema(options: Dict[str, Any], schema: TableSchema) -> None:
    for name in options["columns"]:
        col = _contract_column(schema, name)
        if col.primary_key:
            raise TransformError(f"column {name!r} is in the table's primary_key - it can't be nullified")
        if not col.nullable:
            raise TransformError(f"column {name!r} is NOT NULL in the contract - it can't be nullified")


def _nullify_build(options: Dict[str, Any]) -> Apply:
    columns = options["columns"]

    def apply(rows: List[Row]) -> List[Row]:
        for row in rows:
            for name in columns:
                row[name] = None
        return rows
    return apply


# ============================================================================
# filter_rows - keep the rows that match one condition
# ============================================================================

FILTER_OPS: Dict[str, Callable[[Any, Any], bool]] = {
    "equals": lambda v, x: v == x,
    "not_equals": lambda v, x: v != x,
    "in": lambda v, x: v in x,
    "not_in": lambda v, x: v not in x,
    "is_null": lambda v, _: v is None,
    "is_not_null": lambda v, _: v is not None,
}


def _filter_check(options: Dict[str, Any]) -> None:
    if not isinstance(options.get("column"), str):
        raise TransformError("column must be a contract column name")
    ops = [op for op in FILTER_OPS if op in options]
    if len(ops) != 1:
        raise TransformError(f"needs exactly one condition of {sorted(FILTER_OPS)}, got {ops or 'none'}")
    op = ops[0]
    if op in ("in", "not_in") and not isinstance(options[op], list):
        raise TransformError(f"{op} must be a list")
    if op in ("is_null", "is_not_null") and options[op] is not True:
        raise TransformError(f"{op} must be true")


def _filter_schema(options: Dict[str, Any], schema: TableSchema) -> None:
    _contract_column(schema, options["column"])


def _filter_build(options: Dict[str, Any]) -> Apply:
    column = options["column"]
    op = next(op for op in FILTER_OPS if op in options)
    test, expected = FILTER_OPS[op], options[op]

    def apply(rows: List[Row]) -> List[Row]:
        return [row for row in rows if test(row.get(column), expected)]
    return apply


BUILTINS: Dict[str, Builtin] = {
    "hash_columns": Builtin(frozenset({"columns"}), frozenset({"columns", "salt_env"}),
                            _hash_check, _hash_schema, _hash_build),
    "mask_columns": Builtin(frozenset({"columns", "keep_last", "char"}), frozenset({"columns", "keep_last", "char"}),
                            _mask_check, _mask_schema, _mask_build),
    "nullify_columns": Builtin(frozenset({"columns"}), frozenset({"columns"}),
                               _check_columns, _nullify_schema, _nullify_build),
    "filter_rows": Builtin(frozenset({"column"}), frozenset({"column", *FILTER_OPS}),
                           _filter_check, _filter_schema, _filter_build),
}
