# include/models/models.py
"""
The shapes that cross layers - what a contract is and what moves through a sync. Every layer
reads them: loaders build them, connectors read columns and write tables, the type mapper
and transforms check them, sync carries rows through.

    SourceColumn, TargetColumn, Contract, TableSchema   a contract and a sink's table layout
    Row                                                 one record between source, transforms and sink
    SchemaError                                         a column or contract that isn't what's asked for

Shapes used by one layer stay in that layer: TableSpec (loaders/config.py), ConnParams and
ReadRequest (connectors/base.py), RunResult (sync/runner.py) ...

This module imports nothing from include/, so any layer can import it without a cycle.
"""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

Row = Dict[str, Any]


class SchemaError(ValueError):
    """A schema file is missing, malformed or can't be mapped to the sink - or a column isn't in it"""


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
    # The source table's name as the contract states it (schema: Postgres only)
    database: Optional[str] = None
    schema: Optional[str] = None
    table: Optional[str] = None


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
