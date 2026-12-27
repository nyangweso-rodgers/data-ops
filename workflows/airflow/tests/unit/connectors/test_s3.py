"""S3 source parsing/incremental and sink write/replace/cleanup against a fake boto3 client."""

import gzip
import json
from datetime import datetime, timezone

import pytest

from include.connectors.base import ConnectorError, ConnParams, Endpoint, ReadRequest
from include.connectors.s3 import client as s3_client
from include.connectors.s3 import extract, load
from include.loaders.schema import SourceColumn, TableSchema, TargetColumn

CSV = {"format": "csv", "encoding": "utf-8", "delimiter": ","}
JSONL = {"format": "jsonl", "encoding": "utf-8"}


def _ts(day):
    return datetime(2026, 1, day, tzinfo=timezone.utc)


class FakeS3:
    def __init__(self, objects=None):
        self.objects = dict(objects or {})  # key → (bytes, last_modified)

    def get_paginator(self, name):
        fake = self

        class Paginator:
            def paginate(self, Bucket, Prefix):
                yield {"Contents": [{"Key": k, "LastModified": m, "Size": len(b)}
                                    for k, (b, m) in sorted(fake.objects.items()) if k.startswith(Prefix)]}
        return Paginator()

    def download_fileobj(self, bucket, key, f):
        f.write(self.objects[key][0])

    def put_object(self, Bucket, Key, Body):
        self.objects[Key] = (Body, _ts(28))

    def delete_objects(self, Bucket, Delete):
        for o in Delete["Objects"]:
            self.objects.pop(o["Key"], None)
        return {}


@pytest.fixture
def s3(monkeypatch):
    fake = FakeS3()
    monkeypatch.setattr(extract, "connect", lambda conn: fake)
    monkeypatch.setattr(load, "connect", lambda conn: fake)
    return fake


def test_location_prefix_and_bucket():
    conn = ConnParams(extra={"bucket": "lake"})
    assert s3_client.location(conn, Endpoint(None, "/raw/amt/", "accounts")) == ("lake", "raw/amt/accounts/")
    assert s3_client.location(conn, Endpoint("other", None, "t")) == ("other", "t/")
    with pytest.raises(ConnectorError, match="no bucket"):
        s3_client.location(ConnParams(), Endpoint(None, None, "t"))


def test_csv_and_gzip_jsonl_are_typed_and_rebatched(s3):
    s3.objects = {
        "in/orders/a.csv": (b"id,amount,paid\n1,2.5,true\n2,,false\n", _ts(1)),
        "in/orders/b.jsonl.gz": (gzip.compress(b'{"id": "3", "amount": "4.0", "paid": true}\n'), _ts(2)),
        "in/orders_old/x.csv": (b"id\n99\n", _ts(1)),  # Different prefix - never read
    }
    cols = [SourceColumn("id", "id", type="bigint"), SourceColumn("amount", "amount", type="double"),
            SourceColumn("paid", "paid", type="boolean"), SourceColumn("file", "file", source_path="_file.key")]
    source = extract.S3Source(ConnParams(extra={"bucket": "b"}))

    csv_rows = list(source.read(ReadRequest(Endpoint(None, "in", "orders", options=CSV), cols, 10)))
    assert csv_rows[0][:2] == [{"id": 1, "amount": 2.5, "paid": True, "file": "in/orders/a.csv"},
                               {"id": 2, "amount": None, "paid": False, "file": "in/orders/a.csv"}]

    s3.objects.pop("in/orders/a.csv")
    [[row]] = list(source.read(ReadRequest(Endpoint(None, "in", "orders", options=JSONL), cols, 10)))
    assert row == {"id": 3, "amount": 4.0, "paid": True, "file": "in/orders/b.jsonl.gz"}


def test_last_modified_watermark_skips_old_objects(s3):
    s3.objects = {f"t/{d}.jsonl": (json.dumps({"id": d}).encode(), _ts(d)) for d in (1, 2, 3)}
    cols = [SourceColumn("id", "id"), SourceColumn("modified", "modified", source_path="_file.last_modified")]
    request = ReadRequest(Endpoint("b", None, "t", options=JSONL), cols, 1,
                          incremental_key="modified", last_value=_ts(2), inclusive=False)
    rows = [r for batch in extract.S3Source(ConnParams()).read(request) for r in batch]
    assert rows == [{"id": 3, "modified": _ts(3)}]


def test_format_is_required(s3):
    with pytest.raises(ConnectorError, match="format must be one of"):
        request = ReadRequest(Endpoint("b", None, "t"), [SourceColumn("id", "id")], 100)
        list(extract.S3Source(ConnParams()).read(request))


SCHEMA = TableSchema([], [TargetColumn("id", "int64"), TargetColumn("at", "timestamp[us, tz=UTC]")])


def test_replace_writes_parts_then_deletes_previous(s3):
    s3.objects = {"out/t/old-part-00001.jsonl": (b"{}\n", _ts(1)), "out/t_other/keep.jsonl": (b"{}\n", _ts(1))}
    sink = load.S3Sink(ConnParams())
    sink.prepare(Endpoint("b", "out", "t", options={"format": "jsonl", "compression": "gzip"}), SCHEMA, "replace", [])
    sink.write([{"id": 1, "at": _ts(5)}])
    sink.write([{"id": 2, "at": None}])
    sink.finalize(True)

    keys = sorted(s3.objects)
    assert "out/t_other/keep.jsonl" in keys and "out/t/old-part-00001.jsonl" not in keys
    parts = [k for k in keys if k.startswith("out/t/")]
    assert len(parts) == 2 and all(k.endswith("-part-0000%d.jsonl.gz" % i) for i, k in enumerate(parts, 1))
    first = json.loads(gzip.decompress(s3.objects[parts[0]][0]))
    assert first == {"id": 1, "at": "2026-01-05T00:00:00+00:00"}


def test_failed_run_removes_its_objects(s3):
    sink = load.S3Sink(ConnParams())
    sink.prepare(Endpoint("b", None, "t", options={"format": "csv"}), SCHEMA, "append", [])
    sink.write([{"id": 1, "at": _ts(1)}])
    assert s3.objects
    sink.finalize(False)
    assert not s3.objects


def test_csv_serialization_and_upsert_rejected():
    body = load.serialize([{"id": 1, "at": _ts(1)}, {"id": None, "at": None}], ["id", "at"], "csv")
    assert body.decode() == "id,at\n1,2026-01-01T00:00:00+00:00\n,\n"
    with pytest.raises(ConnectorError, match="can't upsert"):
        load.S3Sink(ConnParams()).prepare(Endpoint("b", None, "t", options={"format": "csv"}), SCHEMA, "upsert", ["id"])
