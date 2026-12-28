# include/parsers/parsers.py
"""
Contract type → how a raw value becomes the Python value the sinks write. For the sources
that hand over text or JSON (APIs, S3 files, Kafka messages) - the SQL sources get typed
values from their drivers and never come here.

A type name means one thing for every source: `date` is "YYYY-MM-DD" whether it came from
Quotable or a Kafka message. What differs per source is WHICH types its contracts use and
what they become in each destination - that's the per-source tables in
include/mappers/type_mapper.py, whose type names must all be here (checked when it loads).

    parse(type_name, value)   None stays None; a type without a parser raises

    string         as sent
    integer        a number as sent, or a string of digits → int
    number         a number as sent, or a numeric string → float
    boolean        true/false as sent, or "true"/"false"/"yes"/"no"/"t"/"f"/"y"/"n"/"1"/"0"
    flag           0 or 1 (number or string) only → bool; anything else breaks the contract (CCS)
    date           "YYYY-MM-DD" (a longer ISO string is cut to its date) → date
    datetime       ISO-8601, without an offset (CCS "YYYY-MM-DD HH:MM:SS") → datetime
    timestamp      ISO-8601 with an offset ("Z", "+03:00", "+0300" as Jira sends) → aware datetime
    epoch_seconds  Unix seconds (number or numeric string) → aware UTC datetime (REST Countries)
    string_list    a JSON array of strings, as sent
    json           an object or array, kept whole (Jira)

An empty string is null for every type but string and flag - an empty CSV cell, or an API
sending "" for "no date"; a flag takes 0 or 1 only, so "" breaks its contract.

A string that doesn't parse as its integer / number / boolean is passed on unchanged, so the
sink rejects it with the value in the message - a bad value is never silently nulled.

Imports nothing from include/: connectors and the type mapper both import it.
"""

from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, Optional

TRUE_STRINGS = {"true", "t", "1", "yes", "y"}
FALSE_STRINGS = {"false", "f", "0", "no", "n"}
EMPTY_KEPT = {"string", "flag"}  # Types that see "" as a value; every other type reads it as null


class ParseError(ValueError):
    """A value the contract's type can't take, or a type no parser knows"""


def _as_sent(value: Any) -> Any:
    return value


def _integer(value: Any) -> Any:
    if isinstance(value, str) and value.lstrip("-").isdigit():
        return int(value)
    return value


def _number(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return value
    return value


def _boolean(value: Any) -> Any:
    if isinstance(value, str) and value.lower() in TRUE_STRINGS | FALSE_STRINGS:
        return value.lower() in TRUE_STRINGS
    return value


def _flag(value: Any) -> bool:
    if value in (0, 1, "0", "1"):
        return value in (1, "1")
    raise ParseError(f"flag column got {value!r} - the contract's flag type takes 0 or 1")


def _date(value: Any) -> Any:
    return date.fromisoformat(value[:10]) if isinstance(value, str) else value


def _iso_datetime(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        from dateutil import parser  # e.g. Jira's "+0300" offsets on older Pythons

        return parser.isoparse(value)


def _epoch_seconds(value: Any) -> datetime:
    if isinstance(value, str) and value.lstrip("-").replace(".", "", 1).isdigit():
        value = float(value)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ParseError(f"epoch_seconds column got {value!r} - the contract's epoch_seconds type takes Unix seconds")
    return datetime.fromtimestamp(value, tz=timezone.utc)


PARSERS: Dict[str, Callable[[Any], Any]] = {
    "string": _as_sent,
    "integer": _integer,
    "number": _number,
    "boolean": _boolean,
    "flag": _flag,
    "date": _date,
    "datetime": _iso_datetime,
    "timestamp": _iso_datetime,
    "epoch_seconds": _epoch_seconds,
    "string_list": _as_sent,
    "json": _as_sent,
}


def parse(type_name: Optional[str], value: Any) -> Any:
    """The raw value as its contract type. None stays None; an untyped column (None) passes as is."""
    if value is None or type_name is None:
        return value
    parser = PARSERS.get(type_name)
    if parser is None:
        raise ParseError(f"no parser for type {type_name!r} - known: {sorted(PARSERS)} (include/parsers/parsers.py)")
    if value == "" and type_name not in EMPTY_KEPT:
        return None
    return parser(value)
