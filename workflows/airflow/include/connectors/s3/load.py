# include/connectors/s3/load.py
"""
S3 sink: one object per batch under s3://<bucket>/<schema>/<destination_table>/,
named <run id>-part-<n>.<ext>[.gz].

    append  - add this run's objects
    replace - add this run's objects, then at finalize() delete every other object
              under the prefix. S3 has no atomic swap: until the delete finishes,
              readers can see old and new objects together.
    upsert  - not supported (files can't be updated in place)

A failed run deletes the objects it wrote, so a retry never leaves duplicates.

destination_options (validated in include/loaders/config.py):
    format:      jsonl | csv | parquet - REQUIRED
    compression: gzip | none (default none; parquet is always compressed internally)
For parquet, the file schema comes from the target column types, which
pyarrow names (what a <SOURCE>_TO_S3 table in include/mappers/type_mapper.py would give) (int64, decimal128(10, 2),
timestamp[us, tz=UTC], list<int32>, ...).
"""

import base64
import csv
import gzip
import io
import json
import logging
import re
import uuid
from datetime import date, datetime, time, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional

from include.connectors.base import (
    ConnectorConnectionError,
    ConnectorValidationError,
    ConnParams,
    Endpoint,
    SinkConnector,
    WriteMode,
)
from include.connectors.s3.client import connect, list_objects, location
from include.models import Row, TableSchema

logger = logging.getLogger(__name__)

SINK_FORMATS = {"jsonl": "jsonl", "csv": "csv", "parquet": "parquet"}  # format → file extension
COMPRESSIONS = {"none", "gzip"}
DELETE_CHUNK = 1000  # delete_objects limit


def serialize(rows: List[Row], columns: List[str], fmt: str, arrow_schema=None) -> bytes:
    if fmt == "jsonl":
        lines = (json.dumps({c: row.get(c) for c in columns}, default=_json_default) for row in rows)
        return ("\n".join(lines) + "\n").encode("utf-8")
    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(columns)
        for row in rows:
            writer.writerow([_csv_value(row.get(c)) for c in columns])
        return buf.getvalue().encode("utf-8")
    if fmt == "parquet":
        import pyarrow as pa
        import pyarrow.parquet as pq

        table = pa.Table.from_pylist([{c: row.get(c) for c in columns} for row in rows], schema=arrow_schema)
        out = io.BytesIO()
        pq.write_table(table, out, compression="snappy")
        return out.getvalue()
    raise ConnectorValidationError(f"S3: unsupported sink format {fmt!r}")


def arrow_schema(schema: TableSchema):
    import pyarrow as pa

    fields = []
    for c in schema.target_columns:
        try:
            fields.append(pa.field(c.name, arrow_type(c.type), nullable=c.nullable))
        except (ValueError, KeyError) as e:
            raise ConnectorValidationError(
                f"S3 parquet: column {c.name} type {c.type!r} is not a pyarrow type name") from e
    return pa.schema(fields)


def arrow_type(name: str):
    """pyarrow type from pyarrow type names (plus any pyarrow alias)"""
    import pyarrow as pa

    name = name.strip()
    match = re.fullmatch(r"decimal(128|256)\((\d+),\s*(\d+)\)", name)
    if match:
        factory = pa.decimal128 if match.group(1) == "128" else pa.decimal256
        return factory(int(match.group(2)), int(match.group(3)))
    match = re.fullmatch(r"timestamp\[(s|ms|us|ns)(?:,\s*tz=([^\]]+))?\]", name)
    if match:
        return pa.timestamp(match.group(1), tz=match.group(2))
    match = re.fullmatch(r"time64\[(us|ns)\]", name)
    if match:
        return pa.time64(match.group(1))
    match = re.fullmatch(r"list<(.+)>", name)
    if match:
        return pa.list_(arrow_type(match.group(1)))
    return pa.type_for_alias(name)


def _csv_value(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, default=_json_default)
    if isinstance(value, (str, int, float)):  # bool included (int subclass)
        return value
    try:
        return _json_default(value)  # datetime → ISO, Decimal → exact string, bytes → base64
    except TypeError:
        return str(value)


class S3Sink(SinkConnector):
    def __init__(self, conn: ConnParams):
        super().__init__(conn)
        self._client = None
        self._mode: Optional[WriteMode] = None
        self._bucket = ""
        self._prefix = ""
        self._format = ""
        self._gzip = False
        self._columns: List[str] = []
        self._arrow_schema = None
        self._run_id = ""
        self._written: List[str] = []

    def prepare(self, endpoint: Endpoint, schema: TableSchema, mode: WriteMode, primary_key: List[str]) -> None:
        if mode == "upsert":
            raise ConnectorValidationError("S3 sink can't upsert - use append or replace")
        options: Dict[str, Any] = endpoint.options
        self._format = options.get("format")
        if self._format not in SINK_FORMATS:
            raise ConnectorValidationError(f"S3 sink: destination_options.format must be one of {sorted(SINK_FORMATS)}")
        compression = options.get("compression") or "none"
        if compression not in COMPRESSIONS:
            raise ConnectorValidationError(
                f"S3 sink: destination_options.compression must be one of {sorted(COMPRESSIONS)}")
        self._gzip = compression == "gzip" and self._format != "parquet"

        self._bucket, self._prefix = location(self.conn, endpoint)
        self._mode = mode
        self._columns = [c.name for c in schema.target_columns]
        if self._format == "parquet":
            self._arrow_schema = arrow_schema(schema)
        self._run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
        self._written = []
        self._client = connect(self.conn)
        logger.info("Prepared s3://%s/%s (mode=%s, format=%s)", self._bucket, self._prefix, mode, self._format)

    def object_key(self, part: int) -> str:
        name = f"{self._prefix}{self._run_id}-part-{part:05d}.{SINK_FORMATS[self._format]}"
        return name + (".gz" if self._gzip else "")

    def write(self, rows: List[Row]) -> int:
        if not rows:
            return 0
        body = serialize(rows, self._columns, self._format, self._arrow_schema)
        if self._gzip:
            body = gzip.compress(body)
        key = self.object_key(len(self._written) + 1)
        self._client.put_object(Bucket=self._bucket, Key=key, Body=body)
        self._written.append(key)
        return len(rows)

    def finalize(self, success: bool) -> None:
        if self._client is None:
            return
        if not success:
            self._delete(self._written)
            return
        if self._mode == "replace":
            keep = set(self._written)
            stale = [o["Key"] for o in list_objects(self._client, self._bucket, self._prefix) if o["Key"] not in keep]
            logger.info("S3 replace: deleting %d previous objects under %s", len(stale), self._prefix)
            self._delete(stale)

    def close(self) -> None:
        self._client = None  # boto3 clients hold no connection to release

    def _delete(self, keys: List[str]) -> None:
        for i in range(0, len(keys), DELETE_CHUNK):
            chunk = keys[i:i + DELETE_CHUNK]
            response = self._client.delete_objects(
                Bucket=self._bucket, Delete={"Objects": [{"Key": k} for k in chunk], "Quiet": True}
            )
            if response.get("Errors"):
                raise ConnectorConnectionError(f"S3: could not delete {response['Errors'][:3]}")


def _json_default(value: Any) -> Any:
    """json.dumps(default=...) for JSONL lines and CSV cells: datetime → ISO, Decimal → exact string, bytes → base64"""
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)  # str, not float - keeps precision
    if isinstance(value, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, (set, frozenset, tuple)):
        return list(value)
    raise TypeError(f"{type(value).__name__} is not JSON serializable")
