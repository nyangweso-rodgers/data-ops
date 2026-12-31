"""Refuse a change to a published contract that would break something in this repo that reads it.

Schema Registry only checks that messages can still be read. It accepts removing a field, or
turning a whole number into a decimal, and a sink then writes NULLs or rounded numbers without an
error. This check looks at who uses each field:

    config/kafka-connect/sink/**.json   topics / topics.regex, and fields.whitelist
                                        (without a whitelist: every field)
    config/consumer/**.yml              topic, and columns

It reads the files, not what is running: apply a changed sink before registering the contract.
"""

import json
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

CONFIG = Path(__file__).resolve().parent.parent / "config"


@dataclass(frozen=True)
class User:
    file: str
    fields: frozenset[str] | None  # None = every field of the topic


def fields_of(schema_type: str, text: str) -> dict[str, str]:
    """{field: type} of a contract, spelled so that equal types compare equal"""
    if schema_type == "AVRO":
        return {f["name"]: _avro_type(f["type"]) for f in json.loads(text)["fields"]}
    body = re.search(r"message Value \{(.*?)\n\}", re.sub(r"//.*", "", text), re.S)
    fields = re.findall(r"^\s*((?:optional |repeated )?)([\w.]+)\s+(\w+)\s*=\s*\d+", body.group(1), re.M) if body else []
    if not fields:
        raise ValueError("no fields found in message Value")
    return {name: label + type_.lstrip(".") for label, type_, name in fields}  # the registry writes .google.type.Date


def _avro_type(type_) -> str:
    if isinstance(type_, dict) and type_.keys() == {"type"}:
        return _avro_type(type_["type"])
    if isinstance(type_, list):
        return " or ".join(map(_avro_type, type_))
    if isinstance(type_, dict) and type_["type"] == "array":
        return f"array of ({_avro_type(type_['items'])})"
    return type_ if isinstance(type_, str) else json.dumps(type_, sort_keys=True)


def users_of(topic: str) -> list[User]:
    """The sinks and consumer contracts that read a topic"""
    users = []
    for path in sorted((CONFIG / "kafka-connect" / "sink").rglob("*.json")):
        config = json.loads(path.read_text(encoding="utf-8"))["config"]
        topics = _names(config.get("topics", ""))
        regex = config.get("topics.regex")
        if topic in topics or (regex and re.fullmatch(regex, topic)):
            users.append(User(_label(path), _names(config.get("fields.whitelist", "")) or None))
    for path in sorted(p for p in (CONFIG / "consumer").rglob("*") if p.suffix in (".yml", ".yaml")):
        contract = yaml.safe_load(path.read_text(encoding="utf-8"))
        if contract["topic"] == topic:
            users.append(User(_label(path), frozenset(c.get("field", c["name"]) for c in contract["columns"])))
    return users


def _names(text: str) -> frozenset[str]:
    return frozenset(n.strip() for n in text.split(",") if n.strip())


def _label(path: Path) -> str:
    return path.relative_to(CONFIG.parent).as_posix()


def problems(new: dict[str, str], history: list[dict[str, str]], users: list[User], allowed: set[str]) -> list[str]:
    """Why this contract can't be registered. history = the fields of each registered version, newest first."""
    # A field's type is compared with the last version that had it, not only with the latest one:
    # putting a removed field back reuses the old version, so the latest still doesn't have it.
    known = {}
    for version in history:
        known = version | known
    latest = history[0] if history else {}
    found = []
    for user in users:
        if user.fields is not None:  # it names its fields, so they must be there
            for field in sorted(user.fields - new.keys()):
                found.append(f"{field} isn't in the contract, but {user.file} uses it: take it out there and apply that first")
        for field, old_type in known.items():
            if field in allowed or (user.fields is not None and field not in user.fields):
                continue
            if field not in new:
                if user.fields is None and field in latest:
                    found.append(f"{field} is removed, and {user.file} uses every field: "
                                 f"check its destination, then rerun with ALLOW={field}")
            elif new[field] != old_type:
                found.append(f"{field} changes from {old_type} to {new[field]}, and {user.file} uses it: "
                             f"change its destination column first, then rerun with ALLOW={field}")
    return found
