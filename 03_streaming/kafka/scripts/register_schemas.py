"""Register the contracts in ../schemas/ in Schema Registry.

Layout:  schemas/<system>/<database>/<schema>/<table>/<format>/<table>.<avsc|proto>
         format: avro (.avsc) | protobuf (.proto)
Each contract describes the message value of the topic  <database>_<format>.<schema>.<table>
and is registered under the subject  <topic>-value
  e.g. schemas/postgres/local_postgres/public/countries/avro/countries.avsc
       -> local_postgres_avro.public.countries-value

Debezium's heartbeat messages need a schema too: schemas/debezium/heartbeat/<format>/ is
registered once per topic prefix (<database>_<format>) found above.

A contract lists the columns to publish; other columns of the table are ignored. Connectors run
with auto.register.schemas=false, so they only publish what is registered here. Register first,
then apply the connectors (apply_connectors.py reads the columns from the same files). Re-running is safe: an
unchanged contract keeps its id and a changed one becomes a new version.

A change that removes or retypes a field one of our sinks uses is refused (contract_check.py).
--allow FIELD lets a change through once its destination is ready for it.

Usage (normally via `make kafka-schemas-apply [SYSTEM=] [DATABASE=] [ALLOW=] [DRY_RUN=1]`):
    uv run --no-project --with pyyaml python register_schemas.py --registry http://localhost:8081
        [--system S] [--database DB] [--allow FIELD,FIELD] [--dry-run]
"""

import argparse
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

from contract_check import fields_of, problems, users_of

SCHEMAS = Path(__file__).resolve().parent.parent / "schemas"
HEARTBEAT = SCHEMAS / "debezium" / "heartbeat"
FORMATS = {"avro": (".avsc", "AVRO"), "protobuf": (".proto", "PROTOBUF")}  # folder -> extension, registry type


def subject_for(path: Path) -> tuple[str, str]:
    """Derive (subject, registry schema type) from a contract's path."""
    parts = path.relative_to(SCHEMAS).parts
    if len(parts) != 6:
        raise ValueError("expected <system>/<database>/<schema>/<table>/<format>/<table>.<avsc|proto>")
    _, database, schema, table, fmt, _ = parts
    if fmt not in FORMATS:
        raise ValueError(f"format folder {fmt!r} must be one of {sorted(FORMATS)}")
    ext, schema_type = FORMATS[fmt]
    if path.name != table + ext:
        raise ValueError(f"file must be named {table + ext!r}")
    return f"{database}_{fmt}.{schema}.{table}-value", schema_type


def _get(registry: str, path: str):
    """GET a registry path as JSON, None if it doesn't exist; raises ValueError if the registry can't answer"""
    try:
        with urllib.request.urlopen(f"{registry}{path}", timeout=30) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise ValueError(f"HTTP {e.code} - {e.read().decode()}") from e
    except urllib.error.URLError as e:
        raise ValueError(f"can't reach {registry}: {e.reason}") from e


def registered(registry: str, subject: str) -> list[dict[str, str]]:
    """The fields of every version of a subject, newest first; empty when it has none"""
    versions = _get(registry, f"/subjects/{subject}/versions") or []
    schemas = [_get(registry, f"/subjects/{subject}/versions/{v}") for v in sorted(versions, reverse=True)]
    return [fields_of(s.get("schemaType", "AVRO"), s["schema"]) for s in schemas if s]


def check(registry: str | None, subject: str, schema_type: str, text: str, allowed: set[str]) -> None:
    """Raise ValueError if a sink or consumer in config/ can't take this contract (registry None = dry run)"""
    history = registered(registry, subject) if registry else []
    found = problems(fields_of(schema_type, text), history, users_of(subject.removesuffix("-value")), allowed)
    if found:
        raise ValueError("not registered\n" + "\n".join(f"          - {f}" for f in found))


def register(registry: str, subject: str, schema_type: str, text: str) -> dict:
    """Register one schema and return the registry's {"id": ...}; raises ValueError if refused."""
    req = urllib.request.Request(
        f"{registry}/subjects/{subject}/versions?normalize=true",
        data=json.dumps({"schemaType": schema_type, "schema": text}).encode(),
        method="POST",
        headers={"Content-Type": "application/vnd.schemaregistry.v1+json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        raise ValueError(f"HTTP {e.code} - {e.read().decode()}") from e
    except urllib.error.URLError as e:
        raise ValueError(f"can't reach {registry}: {e.reason}") from e


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--registry", required=True, metavar="URL")
    p.add_argument("--system", help="e.g. postgres, mysql")
    p.add_argument("--database")
    p.add_argument("--dry-run", action="store_true", help="check files, names and removed fields, don't call the registry (retyped fields need it)")
    p.add_argument("--allow", default="", metavar="FIELD,FIELD",
                   help="fields whose change is accepted: their destinations are ready for it")
    args = p.parse_args()

    allowed = {f.strip() for f in args.allow.split(",") if f.strip()}
    failures = found = 0
    contracts = []  # (path, subject, registry type)
    prefixes = set()  # (<database>_<format>, format)
    for path in sorted(f for f in SCHEMAS.rglob("*") if f.suffix in {ext for ext, _ in FORMATS.values()}):
        if path.is_relative_to(HEARTBEAT):
            continue
        label = path.relative_to(SCHEMAS).as_posix()
        parts = label.split("/")
        if (args.system and parts[0] != args.system) or (args.database and parts[1] != args.database):
            continue
        found += 1
        try:
            contracts.append((path, *subject_for(path)))
            prefixes.add((f"{parts[1]}_{parts[4]}", parts[4]))
        except ValueError as e:
            print(f"  FAIL  {label}: {e}")
            failures += 1

    for prefix, fmt in sorted(prefixes):
        ext, schema_type = FORMATS[fmt]
        contracts.append((HEARTBEAT / fmt / f"heartbeat{ext}", f"__debezium-heartbeat.{prefix}-value", schema_type))

    for path, subject, schema_type in contracts:
        label = path.relative_to(SCHEMAS).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
            if schema_type == "AVRO":
                json.loads(text)
            if not subject.startswith("__debezium-heartbeat."):
                check(None if args.dry_run else args.registry, subject, schema_type, text, allowed)
            if args.dry_run:
                print(f"  ok    {label} -> {subject} (dry run)")
            else:
                print(f"  ok    {subject} (id {register(args.registry, subject, schema_type, text)['id']})")
        except ValueError as e:  # includes json.JSONDecodeError
            print(f"  FAIL  {label}: {e}")
            failures += 1

    print(f"{found} table contract(s), {len(prefixes)} heartbeat(s), {failures} failed")
    return 1 if failures or not found else 0


if __name__ == "__main__":
    sys.exit(main())
