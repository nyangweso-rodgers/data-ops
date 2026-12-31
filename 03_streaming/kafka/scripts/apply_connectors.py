"""Apply Kafka Connect connector configs from ../config/<cluster>/.

Layout:  config/<cluster>/<direction>/<system>/<database>/<table>-<format>.json
         cluster: the Connect service's name - kafka-connect | debezium
         direction: source | sink | cdc     format: json | avro | protobuf
Each file is {"name": ..., "config": {...}} and "name" must equal the name derived
from its path:  <system>-<database>-<table>-<direction>-<format>
  e.g. config/kafka-connect/source/postgres/users/customers-json.json
       -> postgres-users-customers-source-json

Configs are sent with PUT /connectors/<name>/config, which creates or updates the
connector - so re-running is safe and this folder stays the source of truth.

Contracts: a cdc connector with "value.converter.auto.register.schemas": "false" publishes only
the columns in its tables' contracts (../schemas/<system>/<database>/<schema>/<table>/<format>/).
They are sent as column.include.list, so they are listed once, in the contract. Other columns of
the table are ignored; a table without a contract fails.

Sink defaults: every sink gets the settings in ../config/kafka-connect/sink-defaults.json, with
{name} replaced by the connector's name. A setting in the sink's own file wins.

Dead-letter topics: a sink's errors.deadletterqueue.topic.name is created before the sink, with the
retention in ../config/kafka/dead-letter-topics.json. Connect would create it with the broker's
default (7 days) and has no setting for it. An existing topic gets the same retention.

Usage (normally via `make kafka-connectors-apply [CLUSTER=] [DIRECTION=] [SYSTEM=] [DATABASE=] [FORMAT=]`):
    uv run --no-project --with confluent-kafka python apply_connectors.py \
                               --bootstrap localhost:9092 \
                               --cluster kafka-connect=http://localhost:8083 \
                               --cluster debezium=http://localhost:8084 \
                               [--only CLUSTER] [--direction D] [--system S] [--database DB] \
                               [--format F] [--dry-run]
"""

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

CONFIG = Path(__file__).resolve().parent.parent / "config"
SCHEMAS = CONFIG.parent / "schemas"
SINK_DEFAULTS = CONFIG / "kafka-connect" / "sink-defaults.json"
DIRECTIONS = {"source", "sink", "cdc"}
FORMATS = {"json", "avro", "protobuf"}


def request(method: str, url: str, body: dict | None = None) -> tuple[int, dict | str]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode()
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except json.JSONDecodeError:
            return e.code, raw


def parse_path(configs: Path, path: Path) -> dict:
    """Split <direction>/<system>/<database>/<table>-<format>.json into its parts."""
    parts = path.relative_to(configs).parts
    if len(parts) != 4:
        raise ValueError("expected <direction>/<system>/<database>/<table>-<format>.json")
    direction, system, database, filename = parts
    table, _, fmt = path.stem.rpartition("-")
    if direction not in DIRECTIONS:
        raise ValueError(f"direction folder {direction!r} must be one of {sorted(DIRECTIONS)}")
    if not table or fmt not in FORMATS:
        raise ValueError(f"file name must end in -<format>.json with format one of {sorted(FORMATS)}")
    return {"direction": direction, "system": system, "database": database, "table": table, "format": fmt,
            "name": f"{system}-{database}-{table}-{direction}-{fmt}"}


def load(path: Path, expected_name: str) -> dict:
    doc = json.loads(path.read_text(encoding="utf-8"))
    if doc.get("name") != expected_name:
        raise ValueError(f'"name" is {doc.get("name")!r} but the path says it must be {expected_name!r}')
    if not isinstance(doc.get("config"), dict):
        raise ValueError('missing "config" object')
    return doc


def contract_columns(path: Path) -> list[str]:
    """Column names in a contract: an Avro record's fields, or the fields of a .proto's message Value."""
    if not path.is_file():
        raise ValueError(f"no contract at {path.relative_to(SCHEMAS.parent).as_posix()}")
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".avsc":
        columns = [f["name"] for f in json.loads(text)["fields"]]
    else:
        body = re.search(r"message Value \{(.*?)\n\}", re.sub(r"//.*", "", text), re.S)
        columns = re.findall(r"(\w+)\s*=\s*\d+\s*[;\[]", body.group(1)) if body else []
    if not columns:
        raise ValueError(f"no columns found in {path.name}")
    return columns


def apply_contract(config: dict, meta: dict) -> dict:
    """Limit a contract-based cdc connector to the columns in its tables' contracts."""
    if meta["direction"] != "cdc" or config.get("value.converter.auto.register.schemas") != "false":
        return config
    if "column.include.list" in config or "column.exclude.list" in config:
        raise ValueError("columns come from the contract - remove column.include.list / column.exclude.list")
    ext = {"avro": ".avsc", "protobuf": ".proto"}[meta["format"]]
    included = []
    for name in config["table.include.list"].split(","):
        schema, table = name.strip().split(".")
        path = SCHEMAS / meta["system"] / meta["database"] / schema / table / meta["format"] / (table + ext)
        included += [f"{schema}.{table}.{column}" for column in contract_columns(path)]
    return {**config, "column.include.list": ",".join(included)}


def apply_sink_defaults(config: dict, meta: dict) -> dict:
    """Add config/kafka-connect/sink-defaults.json to a sink; its own settings win."""
    if meta["direction"] != "sink":
        return config
    defaults = json.loads(SINK_DEFAULTS.read_text(encoding="utf-8"))
    merged = {**{k: v.replace("{name}", meta["name"]) for k, v in defaults.items()}, **config}
    if merged.get("errors.tolerance") == "all" and not merged.get("errors.deadletterqueue.topic.name"):
        raise ValueError("errors.tolerance is all without a dead-letter topic: bad messages would be dropped silently")
    return merged


def ensure_dead_letter_topic(bootstrap: str, config: dict) -> str | None:
    """Create the sink's dead-letter topic, or correct its retention. Returns what was done, None without one"""
    topic = config.get("errors.deadletterqueue.topic.name")
    if not topic:
        return None
    from confluent_kafka import KafkaException  # only sinks with a dead-letter topic need it
    from confluent_kafka.admin import (AdminClient, AlterConfigOpType, ConfigEntry, ConfigResource, NewTopic,
                                       ResourceType)

    days = json.loads((CONFIG / "kafka" / "dead-letter-topics.json").read_text(encoding="utf-8"))["retention_days"]
    retention = str(int(days * 24 * 60 * 60 * 1000))
    admin = AdminClient({"bootstrap.servers": bootstrap})
    try:
        if topic not in admin.list_topics(timeout=15).topics:
            new = NewTopic(topic, num_partitions=1, config={"cleanup.policy": "delete", "retention.ms": retention},
                           replication_factor=int(config["errors.deadletterqueue.topic.replication.factor"]))
            admin.create_topics([new])[topic].result()
            return f"created {topic}, kept {days} days"
        change = ConfigEntry("retention.ms", retention, incremental_operation=AlterConfigOpType.SET)
        resource = ConfigResource(ResourceType.TOPIC, topic, incremental_configs=[change])
        admin.incremental_alter_configs([resource])[resource].result()
        return f"{topic}, kept {days} days"
    except KafkaException as e:
        raise ValueError(f"dead-letter topic {topic}: {e}") from e


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--cluster", action="append", required=True, metavar="NAME=URL",
                   help="Connect cluster (= its folder in config/) and its REST URL (repeatable)")
    p.add_argument("--bootstrap", required=True, metavar="HOST:PORT", help="broker, for the dead-letter topics")
    p.add_argument("--only", help="apply only this cluster")
    p.add_argument("--direction", choices=sorted(DIRECTIONS))
    p.add_argument("--system", help="e.g. postgres, bigquery, clickhouse")
    p.add_argument("--database", help="database / dataset folder")
    p.add_argument("--format", choices=sorted(FORMATS))
    p.add_argument("--dry-run", action="store_true", help="validate files, don't call the API")
    args = p.parse_args()

    clusters = dict(c.split("=", 1) for c in args.cluster)
    if args.only:
        if args.only not in clusters:
            p.error(f"--only {args.only!r} is not one of {sorted(clusters)}")
        clusters = {args.only: clusters[args.only]}
    filters = {k: getattr(args, k) for k in ("direction", "system", "database", "format") if getattr(args, k)}

    failures = 0
    for cluster, url in clusters.items():
        configs = CONFIG / cluster
        if not configs.is_dir():
            print(f"  FAIL  {cluster}: {configs} does not exist")
            failures += 1
            continue
        selected = []
        for path in sorted(p for p in configs.rglob("*.json") if p != SINK_DEFAULTS):
            label = path.relative_to(configs).as_posix()
            try:
                meta = parse_path(configs, path)
            except ValueError as e:
                print(f"  FAIL  {label}: {e}")
                failures += 1
                continue
            if all(meta[k] == v for k, v in filters.items()):
                selected.append((path, label, meta))

        print(f"== {cluster} ({url}) - {len(selected)} connector(s)")
        applied = []
        for path, label, meta in selected:
            try:
                doc = load(path, meta["name"])
                config = apply_sink_defaults(apply_contract(doc["config"], meta), meta)
            except (ValueError, json.JSONDecodeError) as e:
                print(f"  FAIL  {label}: {e}")
                failures += 1
                continue
            if args.dry_run:
                columns = config.get("column.include.list")
                note = f", {len(columns.split(','))} contract columns" if columns else ""
                if dead_letter := config.get("errors.deadletterqueue.topic.name"):
                    note += f", bad messages to {dead_letter}"
                print(f"  ok    {label} -> {meta['name']} (dry run{note})")
                continue
            try:
                dead_letter = ensure_dead_letter_topic(args.bootstrap, config)
            except (ValueError, KeyError) as e:
                print(f"  FAIL  {doc['name']}: {e}")
                failures += 1
                continue
            if dead_letter:
                print(f"  dead-letter topic: {dead_letter}")
            status, resp = request("PUT", f"{url}/connectors/{doc['name']}/config", config)
            if status in (200, 201):
                print(f"  {'created' if status == 201 else 'updated'}  {doc['name']}")
                applied.append(doc["name"])
            else:
                msg = resp.get("message", resp) if isinstance(resp, dict) else resp
                print(f"  FAIL  {doc['name']}: HTTP {status} - {msg}")
                failures += 1

        if applied:
            time.sleep(3)  # let tasks start before reporting state
            for name in applied:
                status, resp = request("GET", f"{url}/connectors/{name}/status")
                if status == 200:
                    tasks = ", ".join(t["state"] for t in resp.get("tasks", [])) or "no tasks yet"
                    print(f"  state {name}: {resp['connector']['state']} (tasks: {tasks})")

    if failures:
        print(f"\n{failures} connector(s) failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
