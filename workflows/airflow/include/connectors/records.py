# include/connectors/records.py
"""
Record helpers shared by the non-SQL connectors (APIs, S3 files, Kafka messages).

Reading: a raw record (dict) becomes a row keyed by source column name, following
each column's source_path (e.g. fields.status.name, _kafka.offset) and parsing
strings into the column's declared type - the schema is the contract, nothing is
inferred.

Writing: json_default makes rows JSON-serializable for file / message / load-job sinks.
"""

import base64
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional

from include.connectors.base import Row
from include.loaders.schema import SourceColumn

INT_TYPES = {"integer", "int", "bigint", "smallint", "tinyint", "int8", "int16", "int32", "int64", "long"}
FLOAT_TYPES = {"float", "double", "real", "float32", "float64", "double precision"}
BOOL_TYPES = {"boolean", "bool"}
FLAG_TYPES = {"flag"}  # APIs that send booleans as 0/1 (CCS) - anything else fails the read
TRUE_STRINGS = {"true", "t", "1", "yes", "y"}
FALSE_STRINGS = {"false", "f", "0", "no", "n"}


def extract_row(raw: Dict[str, Any], columns: List[SourceColumn]) -> Row:
    return {col.name: coerce(dig(raw, col.source_path or col.name), col.type) for col in columns}


def dig(record: Any, path: str) -> Any:
    """Follow a dotted path; None if any step is missing"""
    value = record
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def coerce(value: Any, type_name: Optional[str]) -> Any:
    """Parse strings (JSON / CSV values) into the Python types the sink drivers understand"""
    if value is None or type_name is None:
        return value
    t = type_name.lower().strip()
    if t in FLAG_TYPES:
        return _flag(value)
    if not isinstance(value, str):
        return value
    if value == "" and t not in ("string", "text") and not t.startswith(("varchar", "char")):
        return None  # Empty CSV cell in a typed column
    if t.startswith("timestamp") or t == "datetime":
        return parse_datetime(value)
    if t == "date":
        return date.fromisoformat(value[:10])
    if t in INT_TYPES and value.lstrip("-").isdigit():
        return int(value)
    if t in FLOAT_TYPES:
        return _try(float, value)
    if t.startswith(("numeric", "decimal")):
        return _try(Decimal, value)
    if t in BOOL_TYPES and value.lower() in TRUE_STRINGS | FALSE_STRINGS:
        return value.lower() in TRUE_STRINGS
    return value


def _flag(value: Any) -> bool:
    """0/1 (number or string) → False/True; any other value breaks the contract"""
    if value in (0, 1, "0", "1"):
        return value in (1, "1")
    raise ValueError(f"flag column got {value!r} - the contract's flag type takes 0 or 1")


def parse_datetime(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        from dateutil import parser  # e.g. Jira's "+0300" offsets on older Pythons

        return parser.isoparse(value)


def json_default(value: Any) -> Any:
    """json.dumps(default=...) for values the json module can't serialize"""
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)  # str, not float - keeps precision
    if isinstance(value, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, (set, frozenset, tuple)):
        return list(value)
    raise TypeError(f"{type(value).__name__} is not JSON serializable")


def _try(parse, value: str) -> Any:
    try:
        return parse(value)
    except (ValueError, InvalidOperation):
        return value  # Leave it to the sink to reject - never silently null a bad value
