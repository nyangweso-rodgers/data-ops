"""Consumer contracts (config/consumer/<system>/<database>/<table>.yml): load and check them."""

import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import yaml

# The MySQL types a column can have, spelled as MySQL shows them (information_schema)
TYPES = re.compile(
    r"(var)?char\([1-9]\d*\)|text|mediumtext|longtext|smallint|int|bigint|double|tinyint\(1\)|json|date"
    r"|datetime(\([1-6]\))?|decimal\([1-9]\d*,\d+\)"
)
NAME = re.compile(r"[A-Za-z0-9_]{1,64}")
FIELDS = {"topic", "format", "group_id", "start", "batch_size", "batch_wait_seconds", "write_attempts",
          "destination", "key", "columns"}


class ContractError(Exception):
    """The contract, the topic's messages and the table don't fit together: a person has to decide."""


@dataclass(frozen=True)
class Column:
    name: str
    type: str
    nullable: bool
    field: str  # message field it is read from


@dataclass(frozen=True)
class Contract:
    name: str  # <system>/<database>/<table>, from the file's path
    topic: str
    format: str
    group_id: str
    start: str
    batch_size: int
    batch_wait_seconds: float
    write_attempts: int
    database: str
    table: str
    key: Column
    columns: tuple[Column, ...]


def _column(raw: dict) -> Column:
    if not isinstance(raw, dict) or not {"name", "type", "nullable"} <= raw.keys() <= {"name", "type", "nullable", "field"}:
        raise ContractError(f"a column needs name, type and nullable (field is optional): {raw}")
    if not NAME.fullmatch(str(raw["name"])):
        raise ContractError(f"bad column name {raw['name']!r}")
    if not TYPES.fullmatch(str(raw["type"])):
        raise ContractError(f"column {raw['name']}: type {raw['type']!r} isn't supported (see TYPES in contract.py)")
    if not isinstance(raw["nullable"], bool):
        raise ContractError(f"column {raw['name']}: nullable must be true or false")
    return Column(raw["name"], raw["type"], raw["nullable"], raw.get("field", raw["name"]))


def load_all(root: Path) -> tuple[list[Contract], dict[str, str]]:
    """Every contract under root, and {name: reason} for those that can't run"""
    contracts, errors = [], {}
    for path in sorted(p for p in root.rglob("*") if p.suffix in (".yml", ".yaml")):
        name = path.relative_to(root).with_suffix("").as_posix()
        try:
            contracts.append(_load(path, name))
        except (ContractError, yaml.YAMLError, UnicodeDecodeError) as e:
            errors[name] = str(e)
    # Two contracts sharing a group would split the topic, and sharing a table would overwrite each other
    for what, value in (("group_id", lambda c: c.group_id), ("destination", lambda c: f"{c.database}.{c.table}".lower())):
        count = Counter(map(value, contracts))
        errors |= {c.name: f"another contract has the same {what}, {value(c)}" for c in contracts if count[value(c)] > 1}
    return [c for c in contracts if c.name not in errors], errors


def _load(path: Path, name: str) -> Contract:
    folders = name.split("/")
    if len(folders) != 3 or folders[0] != "mysql":
        raise ContractError("a contract's path must be mysql/<database>/<table>.yml")
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.keys() != FIELDS:
        raise ContractError(f"settings must be exactly {sorted(FIELDS)}")
    if raw["format"] not in ("avro", "protobuf"):
        raise ContractError(f"format {raw['format']!r} isn't supported, only avro and protobuf")
    if raw["start"] not in ("earliest", "latest"):
        raise ContractError("start must be earliest or latest")
    for number in ("batch_size", "batch_wait_seconds", "write_attempts"):
        if isinstance(raw[number], bool) or not isinstance(raw[number], (int, float)) or raw[number] <= 0:
            raise ContractError(f"{number} must be a number above 0")
    dest = raw["destination"]
    if not isinstance(dest, dict) or dest.keys() != {"database", "table"} or not all(NAME.fullmatch(str(v)) for v in dest.values()):
        raise ContractError("destination needs a database and a table")
    if dest["database"] != folders[1]:
        raise ContractError(f"destination.database is {dest['database']!r}, but the file is in the folder {folders[1]!r}")

    columns = tuple(_column(c) for c in raw["columns"] or [])
    names = [c.name.lower() for c in columns]
    if len(set(names)) != len(names):
        raise ContractError("a column is listed twice")
    key = next((c for c in columns if c.name == raw["key"]), None)
    if key is None or key.nullable or "char(" not in key.type:
        raise ContractError(f"key {raw['key']!r} must be one of the columns, a char or varchar, and not nullable")
    return Contract(name, raw["topic"], raw["format"], raw["group_id"], raw["start"], int(raw["batch_size"]), raw["batch_wait_seconds"],
                    int(raw["write_attempts"]), dest["database"], dest["table"], key, columns)
