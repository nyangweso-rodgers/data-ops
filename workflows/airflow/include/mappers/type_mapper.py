# include/mappers/type_mapper.py
"""
Maps a source contract's column types onto a destination's DDL types - one explicit
table per (source → destination) pair:

    TYPE_MAPS[("mysql", "clickhouse")] = MYSQL_TO_CLICKHOUSE
    map_type("mysql", "varchar(255)", "clickhouse")  →  "Nullable(String)"

A schema in include/schemas/ is a reusable SOURCE contract (what the data is: type,
nullable, primary key); the pair table decides how one destination stores it.

Each table lists every spelling a source uses for a type - MySQL reports `int` but
DDL may say `integer`; Postgres says `integer` in information_schema.data_type and
`int4` in udt_name - so a contract can use whichever spelling it was copied from.

FAILS LOUDLY - there are no defaults:
    - a pair without a table raises MappingError naming the table to add;
    - a type missing from its pair table raises MappingError naming the table;
    - at import, every table of the same source must have the same keys - a type
      added to MYSQL_TO_POSTGRES but not MYSQL_TO_BIGQUERY stops every DAG from
      loading, so the gap shows up when the DAGs are parsed, not halfway through a run.
Nothing is guessed: a silent fallback would create a wrong column (or one the
destination rejects) far from the cause.

Table entries (keys are the source type, lowercase, without parameters):
    "int": "Int32"                       fixed destination type
    "varchar": "varchar({0})"            {0}, {1} = the source type's parameters: varchar(255) → varchar(255)
    "decimal()": "numeric(10,0)"         the type written WITHOUT parameters (here MySQL's own default)
    "decimal": _bigquery_numeric         a function of the parameters, where a template isn't enough
A missing trailing parameter is 0: decimal(10) → numeric(10,0).

Rules shared by every pair (applied once here, not repeated in each table):
    - Primary-key columns are NOT NULL.
    - MySQL: a primary-key column that maps to text becomes MYSQL_TEXT_KEY (varchar(255)) -
      MySQL can't index TEXT without a prefix length.
    - ClickHouse: nullable columns are wrapped in Nullable(...); a nullable column that
      maps to Array/Map/Tuple raises - ClickHouse can't make those Nullable.
    - Postgres arrays (_int4, int4[]): the element is looked up in the same table and
      wrapped per destination - integer[] / Array(Int32) / ARRAY<INT64>. ClickHouse
      arrays can't be Nullable; BigQuery arrays (REPEATED) can't be NOT NULL.
    - Every destination gets a _sync_at column: SYNC_AT_TYPES.

To add a pair: write <SOURCE>_TO_<DESTINATION> with the same keys as the source's
other tables and register it in TYPE_MAPS (plus SYNC_AT_TYPES / ARRAY_TEMPLATES
for a new destination, and STRING_TYPES / LENGTH_TYPES for a new source).
"""

import re
from dataclasses import dataclass
from typing import Callable, Dict, Optional, Set, Tuple, Union

from include.parsers import PARSERS

FILE = "include/mappers/type_mapper.py"

Args = Tuple[str, ...]
Entry = Union[str, Callable[[Args], str]]


class MappingError(ValueError):
    """A type or pair has no mapping - add it where the message says"""


@dataclass(frozen=True)
class SinkType:
    type: str
    nullable: bool  # As created - False also where a destination can't express NULL on the type


# ============================================================================
# Helpers used by the tables
# ============================================================================


def _ints(args: Args, type_name: str) -> Tuple[int, ...]:
    try:
        return tuple(int(a) for a in args)
    except ValueError as e:
        raise MappingError(f"can't read the parameters of {type_name!r}") from e


# MySQL has no real boolean: BOOL is an alias of tinyint(1), and bit(1) is a one-bit
# flag. These widths map to the destination's boolean; other widths stay numeric/binary.
# MySQL 8 drops the display width of integer types except tinyint(1), for this reason.
MYSQL_FLAG_WIDTHS: Dict[str, Tuple[Args, ...]] = {
    "tinyint": (("1",),),
    "bit": ((), ("1",)),  # bit alone is bit(1)
}


def _flag(base: str, boolean: str, otherwise: str) -> Callable[[Args], str]:
    """MySQL flag widths (MYSQL_FLAG_WIDTHS) → boolean; any other width → otherwise"""
    return lambda args: boolean if args in MYSQL_FLAG_WIDTHS[base] else otherwise


def is_mysql_flag(type_name: str) -> bool:
    """True for tinyint(1) / bit(1) - the MySQL reader turns their 0/1 (or b'\\x01') into bool"""
    base, args = parse(type_name)
    return args in MYSQL_FLAG_WIDTHS.get(base, ())


def _bigquery_numeric(args: Args) -> str:
    """NUMERIC holds 29 integer + 9 fraction digits; beyond that BIGNUMERIC"""
    p, s = (_ints(args, "decimal") + (0,))[:2]
    if s <= 9 and p - s <= 29:
        return f"NUMERIC({p}, {s})"
    if s <= 38 and p - s <= 38:
        return f"BIGNUMERIC({p}, {s})"
    return "BIGNUMERIC"


# ============================================================================
# MySQL →
# ============================================================================

MYSQL_TO_POSTGRES: Dict[str, Entry] = {
    # Integer types
    "tinyint": _flag("tinyint", "boolean", "smallint"),  # tinyint(1) is a flag - MYSQL_FLAG_WIDTHS
    "smallint": "smallint",
    "mediumint": "integer",
    "int": "integer",
    "integer": "integer",
    "bigint": "bigint",
    "tinyint unsigned": "smallint",
    "smallint unsigned": "integer",
    "mediumint unsigned": "integer",
    "int unsigned": "bigint",
    "integer unsigned": "bigint",
    "bigint unsigned": "numeric(20,0)",

    # Decimal types
    "float": "real",
    "float unsigned": "real",
    "double": "double precision",
    "double unsigned": "double precision",
    "double precision": "double precision",
    "real": "double precision",
    "decimal": "numeric({0},{1})",
    "decimal()": "numeric(10,0)",
    "numeric": "numeric({0},{1})",
    "numeric()": "numeric(10,0)",

    # Boolean types
    "bool": "boolean",
    "boolean": "boolean",
    "bit": _flag("bit", "boolean", "bytea"),

    # String types
    "char": "varchar({0})",
    "char()": "varchar(1)",
    "varchar": "varchar({0})",
    "tinytext": "text",
    "text": "text",
    "mediumtext": "text",
    "longtext": "text",
    "enum": "text",
    "set": "text",

    # Date/Time types
    "year": "smallint",
    "date": "date",
    "time": "time",
    "datetime": "timestamp",
    "timestamp": "timestamp",

    # Other types
    "json": "jsonb",
    "binary": "bytea",
    "varbinary": "bytea",
    "tinyblob": "bytea",
    "blob": "bytea",
    "mediumblob": "bytea",
    "longblob": "bytea",
}

MYSQL_TO_CLICKHOUSE: Dict[str, Entry] = {
    # Integer types
    "tinyint": _flag("tinyint", "Bool", "Int16"),  # tinyint(1) is a flag - MYSQL_FLAG_WIDTHS
    "smallint": "Int16",
    "mediumint": "Int32",
    "int": "Int32",
    "integer": "Int32",
    "bigint": "Int64",
    "tinyint unsigned": "Int16",
    "smallint unsigned": "Int32",
    "mediumint unsigned": "Int32",
    "int unsigned": "Int64",
    "integer unsigned": "Int64",
    "bigint unsigned": "Decimal(20, 0)",

    # Decimal types
    "float": "Float32",
    "float unsigned": "Float32",
    "double": "Float64",
    "double unsigned": "Float64",
    "double precision": "Float64",
    "real": "Float64",
    "decimal": "Decimal({0}, {1})",
    "decimal()": "Decimal(10, 0)",
    "numeric": "Decimal({0}, {1})",
    "numeric()": "Decimal(10, 0)",

    # Boolean types
    "bool": "Bool",
    "boolean": "Bool",
    "bit": _flag("bit", "Bool", "String"),

    # String types
    "char": "String",
    "varchar": "String",
    "tinytext": "String",
    "text": "String",
    "mediumtext": "String",
    "longtext": "String",
    "enum": "String",
    "set": "String",

    # Date/Time types
    "year": "Int16",
    "date": "Date32",
    "time": "String",
    "datetime": "DateTime64(6)",
    "timestamp": "DateTime64(6)",

    # Other types
    "json": "String",
    "binary": "String",
    "varbinary": "String",
    "tinyblob": "String",
    "blob": "String",
    "mediumblob": "String",
    "longblob": "String",
}

MYSQL_TO_BIGQUERY: Dict[str, Entry] = {
    # Integer types
    "tinyint": _flag("tinyint", "BOOL", "INT64"),  # tinyint(1) is a flag - MYSQL_FLAG_WIDTHS
    "smallint": "INT64",
    "mediumint": "INT64",
    "int": "INT64",
    "integer": "INT64",
    "bigint": "INT64",
    "tinyint unsigned": "INT64",
    "smallint unsigned": "INT64",
    "mediumint unsigned": "INT64",
    "int unsigned": "INT64",
    "integer unsigned": "INT64",
    "bigint unsigned": "NUMERIC(20, 0)",

    # Decimal types
    "float": "FLOAT64",
    "float unsigned": "FLOAT64",
    "double": "FLOAT64",
    "double unsigned": "FLOAT64",
    "double precision": "FLOAT64",
    "real": "FLOAT64",
    "decimal": _bigquery_numeric,
    "decimal()": "NUMERIC(10, 0)",
    "numeric": _bigquery_numeric,
    "numeric()": "NUMERIC(10, 0)",

    # Boolean types
    "bool": "BOOL",
    "boolean": "BOOL",
    "bit": _flag("bit", "BOOL", "BYTES"),

    # String types
    "char": "STRING",
    "varchar": "STRING",
    "tinytext": "STRING",
    "text": "STRING",
    "mediumtext": "STRING",
    "longtext": "STRING",
    "enum": "STRING",
    "set": "STRING",

    # Date/Time types
    "year": "INT64",
    "date": "DATE",
    "time": "TIME",
    "datetime": "DATETIME",
    "timestamp": "DATETIME",

    # Other types
    "json": "JSON",
    "binary": "BYTES",
    "varbinary": "BYTES",
    "tinyblob": "BYTES",
    "blob": "BYTES",
    "mediumblob": "BYTES",
    "longblob": "BYTES",
}

# ============================================================================
# Postgres →
# Spellings: information_schema data_type (integer, character varying, timestamp
# with time zone), udt_name (int4, varchar, timestamptz) and DDL (int, serial).
# ============================================================================

POSTGRES_TO_POSTGRES: Dict[str, Entry] = {
    # Integer types
    "smallint": "smallint",
    "int2": "smallint",
    "smallserial": "smallint",
    "serial2": "smallint",
    "integer": "integer",
    "int": "integer",
    "int4": "integer",
    "serial": "integer",
    "serial4": "integer",
    "bigint": "bigint",
    "int8": "bigint",
    "bigserial": "bigint",
    "serial8": "bigint",

    # Decimal types
    "real": "real",
    "float4": "real",
    "double precision": "double precision",
    "float8": "double precision",
    "float": "double precision",
    "numeric": "numeric({0},{1})",
    "numeric()": "numeric",
    "decimal": "numeric({0},{1})",
    "decimal()": "numeric",

    # Boolean types
    "boolean": "boolean",
    "bool": "boolean",

    # String types
    "varchar": "varchar({0})",
    "varchar()": "text",
    "character varying": "varchar({0})",
    "character varying()": "text",
    "char": "varchar({0})",
    "char()": "varchar(1)",
    "character": "varchar({0})",
    "character()": "varchar(1)",
    "bpchar": "varchar({0})",
    "bpchar()": "text",  # udt_name carries no length - bpchar alone is unbounded
    "text": "text",
    "citext": "text",
    "name": "text",

    # Date/Time types
    "date": "date",
    "time": "time",
    "time without time zone": "time",
    "timetz": "time",
    "time with time zone": "time",
    "timestamp": "timestamp",
    "timestamp without time zone": "timestamp",
    "timestamptz": "timestamptz",
    "timestamp with time zone": "timestamptz",

    # Other types
    "inet": "text",
    "cidr": "text",
    "macaddr": "text",
    "json": "jsonb",
    "jsonb": "jsonb",
    "uuid": "uuid",
    "bytea": "bytea",
}

POSTGRES_TO_CLICKHOUSE: Dict[str, Entry] = {
    # Integer types
    "smallint": "Int16",
    "int2": "Int16",
    "smallserial": "Int16",
    "serial2": "Int16",
    "integer": "Int32",
    "int": "Int32",
    "int4": "Int32",
    "serial": "Int32",
    "serial4": "Int32",
    "bigint": "Int64",
    "int8": "Int64",
    "bigserial": "Int64",
    "serial8": "Int64",

    # Decimal types
    "real": "Float32",
    "float4": "Float32",
    "double precision": "Float64",
    "float8": "Float64",
    "float": "Float64",
    "numeric": "Decimal({0}, {1})",
    "numeric()": "Decimal(76, 38)",
    "decimal": "Decimal({0}, {1})",
    "decimal()": "Decimal(76, 38)",

    # Boolean types
    "boolean": "Bool",
    "bool": "Bool",

    # String types
    "varchar": "String",
    "character varying": "String",
    "char": "String",
    "character": "String",
    "bpchar": "String",
    "text": "String",
    "citext": "String",
    "name": "String",

    # Date/Time types
    "date": "Date32",
    "time": "String",
    "time without time zone": "String",
    "timetz": "String",
    "time with time zone": "String",
    "timestamp": "DateTime64(6)",
    "timestamp without time zone": "DateTime64(6)",
    "timestamptz": "DateTime64(6, 'UTC')",
    "timestamp with time zone": "DateTime64(6, 'UTC')",

    # Other types
    "inet": "String",
    "cidr": "String",
    "macaddr": "String",
    "json": "String",
    "jsonb": "String",
    "uuid": "UUID",
    "bytea": "String",
}

POSTGRES_TO_BIGQUERY: Dict[str, Entry] = {
    # Integer types
    "smallint": "INT64",
    "int2": "INT64",
    "smallserial": "INT64",
    "serial2": "INT64",
    "integer": "INT64",
    "int": "INT64",
    "int4": "INT64",
    "serial": "INT64",
    "serial4": "INT64",
    "bigint": "INT64",
    "int8": "INT64",
    "bigserial": "INT64",
    "serial8": "INT64",

    # Decimal types
    "real": "FLOAT64",
    "float4": "FLOAT64",
    "double precision": "FLOAT64",
    "float8": "FLOAT64",
    "float": "FLOAT64",
    "numeric": _bigquery_numeric,
    "numeric()": "BIGNUMERIC",
    "decimal": _bigquery_numeric,
    "decimal()": "BIGNUMERIC",

    # Boolean types
    "boolean": "BOOL",
    "bool": "BOOL",

    # String types
    "varchar": "STRING",
    "character varying": "STRING",
    "char": "STRING",
    "character": "STRING",
    "bpchar": "STRING",
    "text": "STRING",
    "citext": "STRING",
    "name": "STRING",

    # Date/Time types
    "date": "DATE",
    "time": "TIME",
    "time without time zone": "TIME",
    "timetz": "TIME",
    "time with time zone": "TIME",
    "timestamp": "DATETIME",
    "timestamp without time zone": "DATETIME",
    "timestamptz": "TIMESTAMP",
    "timestamp with time zone": "TIMESTAMP",

    # Other types
    "inet": "STRING",
    "cidr": "STRING",
    "macaddr": "STRING",
    "json": "JSON",
    "jsonb": "JSON",
    "uuid": "STRING",
    "bytea": "BYTES",
}

# ============================================================================
# APIs - one table per API, never one generic api type: each API's JSON has its own
# shapes. Contract source.type names the API (type: jira_api → JIRA_API_TO_<DESTINATION>).
# Add a table per destination when a pipeline needs it.
# ============================================================================

# Jira Cloud REST v3 / Agile: ids and keys are strings; datetimes are ISO-8601 with
# an offset (2024-01-31T10:15:00.000+0300) → timezone-aware; duedate is a plain date.
JIRA_API_TO_POSTGRES: Dict[str, Entry] = {
    # Integer types
    "integer": "bigint",

    # Decimal types
    "number": "double precision",  # e.g. story points

    # Boolean types
    "boolean": "boolean",

    # String types
    "string": "text",

    # Date/Time types
    "timestamp": "timestamptz",
    "date": "date",

    # Other types
    "json": "jsonb",  # objects / arrays kept whole (labels, components, ...)
}

# CCS (Call Center Studio) GET /v3/calls: flags are 0/1; dates are "YYYY-MM-DD HH:MM:SS"
# without an offset.
CCS_API_TO_CLICKHOUSE: Dict[str, Entry] = {
    # Integer types
    "integer": "Int32",  # Durations in seconds and csat_score - Int32 holds 68 years of seconds

    # Boolean types
    "flag": "Bool",  # As every other flag in this file - the reader turns 0/1 into true/false

    # String types
    "string": "String",

    # Date/Time types
    "datetime": "DateTime64(6)",
}

# Quotable (GET /quotes/random) - the public test API: dates are "YYYY-MM-DD", tags a list.
QUOTES_API_TO_POSTGRES: Dict[str, Entry] = {
    # Integer types
    "integer": "integer",

    # String types
    "string": "text",

    # Date/Time types
    "date": "date",

    # Other types
    "string_list": "text[]",
}

QUOTES_API_TO_CLICKHOUSE: Dict[str, Entry] = {
    # Integer types
    "integer": "Int32",

    # String types
    "string": "String",

    # Date/Time types
    "date": "Date32",

    # Other types
    "string_list": "Array(String)",  # ClickHouse arrays can't be Nullable - the contract column must be NOT NULL
}

QUOTES_API_TO_MYSQL: Dict[str, Entry] = {
    # Integer types
    "integer": "int",

    # String types
    "string": "text",  # varchar(255) on a primary key - MYSQL_TEXT_KEY

    # Date/Time types
    "date": "date",

    # Other types
    "string_list": "json",  # MySQL has no arrays - a JSON array
}

# REST Countries v5 (GET /countries/v5) - JSON values as sent: numbers stay numbers, lists stay lists.
RESTCOUNTRIES_API_TO_POSTGRES: Dict[str, Entry] = {
    # Integer types
    "integer": "bigint",  # population - beyond int4 for the largest countries

    # Floating-point types
    "number": "double precision",  # area in km²

    # Boolean types
    "boolean": "boolean",

    # String types
    "string": "text",

    # Date/Time types
    "epoch_seconds": "timestamptz",  # _meta.lastUpdatedTimestamp - Unix seconds, read as UTC

    # Other types
    "string_list": "text[]",
}

# World Bank Indicators API v2: values are JSON numbers (some sent as strings, e.g. latitude)
WORLDBANK_API_TO_POSTGRES: Dict[str, Entry] = {
    # Integer types
    "integer": "integer",  # decimal - a digit count

    # Floating-point types
    "number": "double precision",  # indicator values (GDP in US$ reaches 1e14), coordinates

    # String types
    "string": "text",

    # Date/Time types
    "date": "date",  # source_last_updated, sources.last_updated - YYYY-MM-DD

    # Other types
    "json": "jsonb",  # indicators.topics - a list of {id, value}, kept whole
}

# ============================================================================
# Registry - (contract source.type, sink connector) → table
# ============================================================================

TYPE_MAPS: Dict[Tuple[str, str], Dict[str, Entry]] = {
    ("mysql", "postgres"): MYSQL_TO_POSTGRES,
    ("mysql", "clickhouse"): MYSQL_TO_CLICKHOUSE,
    ("mysql", "bigquery"): MYSQL_TO_BIGQUERY,
    ("postgres", "postgres"): POSTGRES_TO_POSTGRES,
    ("postgres", "clickhouse"): POSTGRES_TO_CLICKHOUSE,
    ("postgres", "bigquery"): POSTGRES_TO_BIGQUERY,
    ("jira_api", "postgres"): JIRA_API_TO_POSTGRES,
    ("ccs_api", "clickhouse"): CCS_API_TO_CLICKHOUSE,
    ("quotes_api", "postgres"): QUOTES_API_TO_POSTGRES,
    ("quotes_api", "clickhouse"): QUOTES_API_TO_CLICKHOUSE,
    ("quotes_api", "mysql"): QUOTES_API_TO_MYSQL,
    ("restcountries_api", "postgres"): RESTCOUNTRIES_API_TO_POSTGRES,
    ("worldbank_api", "postgres"): WORLDBANK_API_TO_POSTGRES,
}

SOURCES = sorted({source for source, _ in TYPE_MAPS})
SINKS = sorted({sink for _, sink in TYPE_MAPS})

SYNC_AT_TYPES = {
    "postgres": "timestamptz",
    "clickhouse": "DateTime64(6, 'UTC')",
    "bigquery": "TIMESTAMP",
    "mysql": "datetime(6)",  # No time zone type in MySQL - the value is UTC
}
ARRAY_TEMPLATES = {
    "postgres": "{}[]",
    "clickhouse": "Array({})",
    "bigquery": "ARRAY<{}>",
    "mysql": "json",  # No arrays in MySQL - a JSON array, whatever the element
}
# MySQL can't index TEXT without a prefix length, so a primary-key column mapped to text gets this
MYSQL_TEXT_KEY = "varchar(255)"

# Source types that hold text - for transforms that write strings (hash, mask)
STRING_TYPES: Dict[str, Set[str]] = {
    "mysql": {"char", "varchar", "tinytext", "text", "mediumtext", "longtext", "enum", "set"},
    "postgres": {"varchar", "character varying", "char", "character", "bpchar", "text", "citext", "name"},
    "jira_api": {"string"},
    "ccs_api": {"string"},
    "quotes_api": {"string"},
    "restcountries_api": {"string"},
    "worldbank_api": {"string"},
}
# String types whose parameter is a length: varchar(255) → 255
LENGTH_TYPES: Dict[str, Set[str]] = {
    "mysql": {"char", "varchar"},
    "postgres": {"varchar", "character varying", "char", "character", "bpchar"},
    "jira_api": set(),
    "ccs_api": set(),
    "quotes_api": set(),
    "restcountries_api": set(),
    "worldbank_api": set(),
}


# Sources whose values arrive as JSON / text and go through include/parsers/ (the SQL sources'
# drivers hand over typed values): every *_api dialect - the suffix API contracts carry
PARSED_SOURCE_SUFFIX = "_api"


def _table_name(source: str, sink: str) -> str:
    return f"{source.upper()}_TO_{sink.upper()}"


def _check_tables() -> None:
    """Tables of the same source have the same keys; per-sink and per-source extras exist - run at import"""
    problems = []
    for source in SOURCES:
        # "decimal()" entries are per-destination detail - compare the types themselves
        tables = {
            _table_name(s, d): {key.removesuffix("()") for key in t}
            for (s, d), t in TYPE_MAPS.items()
            if s == source
        }
        every = set().union(*tables.values())
        for name, keys in tables.items():
            if missing := sorted(every - keys):
                problems.append(f"{name} is missing {missing} (in another {source.upper()}_TO_* table)")
        if source not in STRING_TYPES or source not in LENGTH_TYPES:
            problems.append(f"{source!r} is missing from STRING_TYPES / LENGTH_TYPES")
            continue
        if stray := sorted(STRING_TYPES[source] - every):
            problems.append(f"STRING_TYPES[{source!r}] has {stray}, which no {source.upper()}_TO_* table maps")
        if stray := sorted(LENGTH_TYPES[source] - STRING_TYPES[source]):
            problems.append(f"LENGTH_TYPES[{source!r}] has {stray}, which are not in STRING_TYPES")
        # API contracts are read from JSON: every type their tables map must have a parser
        if source.endswith(PARSED_SOURCE_SUFFIX) and (unparsed := sorted(every - set(PARSERS))):
            problems.append(f"{source.upper()}_TO_* tables map {unparsed}, which include/parsers/parsers.py "
                            "can't parse")
    for sink in SINKS:
        for constant, templates in (("SYNC_AT_TYPES", SYNC_AT_TYPES), ("ARRAY_TEMPLATES", ARRAY_TEMPLATES)):
            if sink not in templates:
                problems.append(f"{sink!r} is missing from {constant}")
    if problems:
        raise MappingError(f"type tables in {FILE} are incomplete:\n  " + "\n  ".join(problems))


_check_tables()


# ============================================================================
# Lookup
# ============================================================================


def parse(type_name: str) -> Tuple[str, Args]:
    """
    'DECIMAL(10, 2)' → ('decimal', ('10', '2'))
    'int(11) unsigned zerofill' → ('int unsigned', ('11',))
    'timestamp(3) with time zone' → ('timestamp with time zone', ('3',))
    """
    text = " ".join(str(type_name).strip().lower().split())
    match = re.search(r"\(([^()]*)\)", text)
    args = (
        tuple(a.strip() for a in match.group(1).split(","))
        if match and match.group(1).strip()
        else ()
    )
    base = " ".join(re.sub(r"\([^()]*\)", " ", text).split()).removesuffix(" zerofill")
    return base, args


def _table(source: str, sink: str) -> Tuple[Dict[str, Entry], str]:
    name = _table_name(source, sink)
    if (source, sink) not in TYPE_MAPS:
        raise MappingError(
            f"no type mapping from {source} to {sink} - add {name} to TYPE_MAPS in {FILE}"
        )
    return TYPE_MAPS[(source, sink)], name


def _render(
    table: Dict[str, Entry],
    table_name: str,
    base: str,
    args: Args,
    type_name: str,
) -> str:
    key = f"{base}()" if not args and f"{base}()" in table else base
    if key not in table:
        others = f"{table_name.split('_TO_')[0]}_TO_*"
        raise MappingError(
            f"type {type_name!r} is missing from {table_name} - add {base!r} to it in {FILE} "
            f"(and to every other {others} table)"
        )
    entry = table[key]
    if callable(entry):
        return entry(args)
    needed = max((int(i) + 1 for i in re.findall(r"\{(\d+)\}", entry)), default=0)
    if not needed:
        return entry
    if not args:
        raise MappingError(
            f"type {type_name!r} needs parameters for {table_name}[{base!r}] - "
            f"add a {base + '()'!r} entry for the unparameterized form in {FILE}"
        )
    values = _ints(args, type_name) + (0,) * needed  # Missing trailing parameters are 0
    return entry.format(*values[:needed])


def map_type(
    source: str,
    type_name: str,
    sink: str,
    nullable: bool = True,
    primary_key: bool = False,
) -> SinkType:
    """Contract type → destination DDL type, e.g. map_type("mysql", "tinyint", "clickhouse") → Nullable(Int16)"""
    table, table_name = _table(source, sink)
    base, args = parse(type_name)
    nullable = nullable and not primary_key

    if source == "postgres" and (base.startswith("_") or base.endswith("[]")):  # _int4 (udt_name) / int4[]
        element = base[1:] if base.startswith("_") else base[:-2]
        if element.startswith("_") or element.endswith("[]"):
            raise MappingError(f"nested arrays are not supported: {type_name!r}")
        name = ARRAY_TEMPLATES[sink].format(_render(table, table_name, element, args, type_name))
        if sink == "clickhouse":
            return SinkType(name, False)  # Arrays can't be Nullable
        if sink == "bigquery":
            return SinkType(name, True)  # REPEATED can't be NOT NULL - a NULL array is stored as empty
        return SinkType(name, nullable)

    name = _render(table, table_name, base, args, type_name)
    if sink == "mysql" and primary_key and name == "text":
        name = MYSQL_TEXT_KEY
    if sink == "clickhouse" and nullable:
        if name.startswith(("Array(", "Map(", "Tuple(")):
            raise MappingError(f"type {type_name!r} maps to {name} in {table_name}, which ClickHouse can't make "
                               "Nullable - declare the column nullable: false in the contract")
        name = f"Nullable({name})"
    return SinkType(name, nullable)


def sync_at_type(sink: str) -> SinkType:
    if sink not in SYNC_AT_TYPES:
        raise MappingError(
            f"no _sync_at type for {sink} - add it to SYNC_AT_TYPES in {FILE}"
        )
    name = SYNC_AT_TYPES[sink]
    return SinkType(f"Nullable({name})" if sink == "clickhouse" else name, True)


def string_length(source: str, type_name: str) -> Tuple[bool, Optional[int]]:
    """(is a string type, its declared length or None) - for transforms that write strings"""
    base, args = parse(type_name)
    if base not in STRING_TYPES.get(source, ()):
        return False, None
    length = _ints(args, type_name)[0] if args and base in LENGTH_TYPES[source] else None
    return True, length
