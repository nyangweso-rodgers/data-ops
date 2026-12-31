"""One decoded message -> one row, with every value checked against the column's MySQL type.

Nothing is guessed or cut to fit: a value the type can't hold exactly raises ContractError.
"""

import json
import re
from datetime import date, datetime, timezone
from decimal import Decimal

from contract import Column, Contract, ContractError

INT_BITS = {"smallint": 16, "int": 32, "bigint": 64}
TEXT_BYTES = {"text": 2**16 - 1, "mediumtext": 2**24 - 1, "longtext": 2**32 - 1}


def _convert(value, type_: str):
    base, *args = re.findall(r"\w+", type_)
    if base in ("char", "varchar") and isinstance(value, str) and len(value) <= int(args[0]):
        return value
    if base in TEXT_BYTES and isinstance(value, str) and len(value.encode()) <= TEXT_BYTES[base]:
        return value
    if base == "tinyint" and isinstance(value, bool):
        return int(value)
    if base in INT_BITS and isinstance(value, int) and not isinstance(value, bool):
        if -(2 ** (INT_BITS[base] - 1)) <= value < 2 ** (INT_BITS[base] - 1):
            return value
    if base == "double" and isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if base == "decimal" and isinstance(value, Decimal) and value.is_finite():
        precision, scale = map(int, args)
        if value == round(value, scale) and abs(value) < Decimal(10) ** (precision - scale):
            return value
    if base == "json" and isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    if base == "date" and isinstance(value, date) and not isinstance(value, datetime):
        return value
    if base == "datetime":
        if isinstance(value, str):  # Debezium's timestamptz: ISO 8601
            value = datetime.fromisoformat(value)
        if isinstance(value, datetime) and value.tzinfo:  # MySQL datetime has no time zone: store UTC
            return value.astimezone(timezone.utc).replace(tzinfo=None)
    raise ValueError(f"{value!r:.80} ({type(value).__name__}) doesn't fit {type_}")


def _value(message: dict, column: Column):
    if column.field not in message:
        raise ContractError(f"the message has no field {column.field!r} (removed from the published contract?)")
    value = message[column.field]
    if value is None:
        if not column.nullable:
            raise ContractError(f"{column.name} is null, but the contract says nullable: false")
        return None
    try:
        return _convert(value, column.type)
    except ValueError as e:
        raise ContractError(f"{column.name}: {e}") from e


def to_row(message: dict, contract: Contract) -> tuple:
    """Values in the order of contract.columns"""
    return tuple(_value(message, c) for c in contract.columns)
