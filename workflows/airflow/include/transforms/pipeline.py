# include/transforms/pipeline.py
"""
Parses a route's `transforms:` list and builds it against the table's contract.

Entry forms (applied in order):
    - hash_columns                          # built-in, no options
    - hash_columns: {columns: [email]}      # built-in with options
    - custom.amt.drop_test_accounts         # include/transforms/custom/amt/drop_test_accounts.py
    - custom.amt.drop_test_accounts: {...}  # options passed as keyword arguments

A custom module defines:
    def transform(rows, **options) -> rows      # REQUIRED - rows keyed by contract column names
    def check(schema, **options) -> None        # optional - raise to reject the config at build time

Rows go in and out keyed by contract (source) column names. A transform may
change values or drop rows, never add columns: the destination table comes from
the contract, so a new column belongs in the contract.
"""

import importlib
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from include.connectors.base import Row
from include.loaders.schema import TableSchema
from include.transforms.builtin import BUILTINS
from include.transforms.errors import TransformError

Entry = Tuple[str, Dict[str, Any]]

CUSTOM_PREFIX = "custom."
CUSTOM_ROOT = Path(__file__).resolve().parent / "custom"
NAME_PATTERN = re.compile(r"[a-z_][a-z0-9_]*(\.[a-z_][a-z0-9_]*)*")


def is_custom(name: str) -> bool:
    return name.startswith(CUSTOM_PREFIX)


def custom_module_path(name: str) -> Path:
    """custom.amt.drop_test_accounts → include/transforms/custom/amt/drop_test_accounts.py"""
    return CUSTOM_ROOT.joinpath(*name[len(CUSTOM_PREFIX):].split(".")).with_suffix(".py")


def parse_entries(raw: Any) -> List[Entry]:
    """Validate the config shape and the built-ins' options - no schema, no imports (DAG parsing)"""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise TransformError(f"transforms must be a list, got {type(raw).__name__}")

    entries: List[Entry] = []
    for item in raw:
        if isinstance(item, str):
            name, options = item, {}
        elif isinstance(item, dict) and len(item) == 1:
            name, options = next(iter(item.items()))
            options = {} if options is None else options
        else:
            raise TransformError(f"each transform must be a name or {{name: {{options}}}}, got {item!r}")

        if not isinstance(name, str) or not NAME_PATTERN.fullmatch(name):
            raise TransformError(f"invalid transform name {name!r}")
        if not isinstance(options, dict):
            raise TransformError(f"{name}: options must be a mapping, got {options!r}")

        if name in BUILTINS:
            BUILTINS[name].check(name, options)
        elif not is_custom(name):
            raise TransformError(
                f"unknown transform {name!r}. Built-ins: {sorted(BUILTINS)}; "
                f"custom ones are named {CUSTOM_PREFIX}<module> (include/transforms/custom/)"
            )
        entries.append((name, options))
    return entries


class TransformPipeline:
    def __init__(self, steps: List[Tuple[str, Callable[[List[Row]], Any]]], schema: TableSchema):
        self.steps = steps
        self.names = [name for name, _ in steps]
        self._contract_columns = {c.name for c in schema.source_columns}

    def __bool__(self) -> bool:
        return bool(self.steps)

    def apply(self, rows: List[Row]) -> List[Row]:
        if not self.steps:
            return rows
        rows = [dict(row) for row in rows]  # Never mutate the source's rows
        for name, step in self.steps:
            allowed = self._contract_columns.union(*rows)
            rows = _checked(name, step(rows), allowed)
        return rows


def check(raw: Any, schema: TableSchema) -> None:
    """
    Check every transform against the contract without building it - for DAG parsing.
    Built-ins: options + contract (never needs run-time env, e.g. the hash salt).
    Custom: imports the module and runs its check(schema); a module whose file doesn't
    exist yet is skipped (the config loader warns, the task fails at run time).
    """
    for name, options in parse_entries(raw):
        if name in BUILTINS:
            BUILTINS[name].check_schema(name, options, schema)
        elif custom_module_path(name).exists():
            _load_custom(name, options, schema)


def build(raw: Any, schema: TableSchema) -> TransformPipeline:
    """Parse + check every transform against the contract; fails before any connector opens"""
    steps = []
    for name, options in parse_entries(raw):
        if name in BUILTINS:
            steps.append((name, BUILTINS[name].build(name, options, schema)))
        else:
            steps.append((name, _load_custom(name, options, schema)))
    return TransformPipeline(steps, schema)


def _load_custom(name: str, options: Dict[str, Any], schema: TableSchema) -> Callable[[List[Row]], Any]:
    module_name = f"include.transforms.{name}"
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as e:
        raise TransformError(f"{name}: no module {module_name} ({custom_module_path(name)})") from e

    transform = getattr(module, "transform", None)
    if not callable(transform):
        raise TransformError(f"{name}: {module_name} must define transform(rows, **options)")
    check: Optional[Callable] = getattr(module, "check", None)
    if callable(check):
        try:
            check(schema, **options)
        except TransformError:
            raise
        except Exception as e:
            raise TransformError(f"{name}: {e}") from e
    return lambda rows: transform(rows, **options)


def _checked(name: str, out: Any, allowed: set) -> List[Row]:
    if out is None:
        raise TransformError(f"transform {name!r} returned None - return the rows")
    rows = list(out)
    added = set()
    for row in rows:
        if not isinstance(row, dict):
            raise TransformError(f"transform {name!r} returned a {type(row).__name__}, expected dict rows")
        added.update(row.keys() - allowed)
    if added:
        raise TransformError(
            f"transform {name!r} added columns {sorted(added)} - transforms can't add columns; "
            "add them to the contract instead"
        )
    return rows
