# include/connectors/s3/extract.py
"""
S3 source: reads every object under s3://<bucket>/<schema>/<table>/ (oldest first).

source_options:
    format:      jsonl | json (array of records) | csv (header row) | parquet - REQUIRED
    encoding:    REQUIRED for jsonl, json and csv (e.g. utf-8)
    delimiter:   REQUIRED for csv (e.g. ",")
    Objects ending in .gz are gunzipped.

Values are parsed into each source column's declared type (CSV cells are strings);
nothing is inferred. Besides the record's own fields, source_path can point at
the object: _file.key, _file.last_modified, _file.size.

Incremental: if incremental_key's source_path is _file.last_modified, whole
objects older than the watermark are skipped (cheap). Any other incremental_key
filters row by row after reading - correct, but every object is read each run.
"""

import csv
import gzip
import io
import json
import logging
import tempfile
from typing import Any, Dict, Iterator, List

from include.connectors.base import ConnectorValidationError, ReadRequest, SourceConnector
from include.connectors.s3.client import connect, file_format, list_objects, location
from include.models import Row, SourceColumn
from include.parsers import parse

logger = logging.getLogger(__name__)

FILE_PATH_LAST_MODIFIED = "_file.last_modified"


def parse_records(fileobj, fmt: str, key: str, options: Dict[str, Any], batch_size: int) -> Iterator[Dict[str, Any]]:
    """Yield raw records (dicts) from one downloaded object"""
    if fmt == "parquet":
        try:
            import pyarrow.parquet as pq
        except ImportError as e:  # pragma: no cover - depends on the image
            raise ConnectorValidationError("S3: format parquet needs pyarrow") from e
        for record_batch in pq.ParquetFile(fileobj).iter_batches(batch_size=batch_size):
            yield from record_batch.to_pylist()
        return

    raw = gzip.GzipFile(fileobj=fileobj) if key.endswith(".gz") else fileobj
    text = io.TextIOWrapper(raw, encoding=_option(options, "encoding", fmt), newline="")
    if fmt == "jsonl":
        for n, line in enumerate(text, start=1):
            if line.strip():
                record = json.loads(line)
                if not isinstance(record, dict):
                    raise ConnectorValidationError(f"S3: {key} line {n} is not a JSON object")
                yield record
    elif fmt == "json":
        data = json.load(text)
        if not isinstance(data, list):
            raise ConnectorValidationError(f"S3: {key} must hold a JSON array of objects")
        yield from data
    elif fmt == "csv":
        yield from csv.DictReader(text, delimiter=_option(options, "delimiter", fmt))


def _option(options: Dict[str, Any], name: str, fmt: str) -> Any:
    """An option the format needs - from the pipeline config, never defaulted here"""
    if options.get(name) in (None, ""):
        raise ConnectorValidationError(f"S3: format {fmt} needs source_options.{name} - set it in the pipeline config")
    return options[name]


class S3Source(SourceConnector):
    def read(self, request: ReadRequest) -> Iterator[List[Row]]:
        if request.endpoint.query:
            raise ConnectorValidationError("S3 sources don't take a query")
        options = request.endpoint.options
        fmt = file_format(options)
        bucket, prefix = location(self.conn, request.endpoint)

        file_cutoff, row_filter = self._incremental(request)
        client = connect(self.conn)
        objects = sorted(list_objects(client, bucket, prefix), key=lambda o: (o["LastModified"], o["Key"]))
        if file_cutoff is not None:
            objects = [o for o in objects if _after(o["LastModified"], file_cutoff, request.inclusive)]
        logger.info("S3: %d objects to read under s3://%s/%s", len(objects), bucket, prefix)

        batch: List[Row] = []
        for obj in objects:
            meta = {"key": obj["Key"], "last_modified": obj["LastModified"], "size": obj.get("Size")}
            with tempfile.TemporaryFile() as f:  # Spooled to disk: large objects never sit in memory
                client.download_fileobj(bucket, obj["Key"], f)
                f.seek(0)
                for record in parse_records(f, fmt, obj["Key"], options, request.batch_size):
                    row = _extract_record({**record, "_file": meta}, request.columns)
                    if row_filter is not None and not row_filter(row):
                        continue
                    batch.append(row)
                    if len(batch) >= request.batch_size:
                        yield batch
                        batch = []
        if batch:
            yield batch

    @staticmethod
    def _incremental(request: ReadRequest):
        """(object LastModified cutoff, row predicate) - at most one is set"""
        if not request.incremental_key or request.last_value is None:
            return None, None
        column = next(c for c in request.columns if c.name == request.incremental_key)
        if column.source_path == FILE_PATH_LAST_MODIFIED:
            return request.last_value, None
        logger.warning("S3: incremental_key %s filters rows after reading - every object is read each run",
                       request.incremental_key)
        key, last = request.incremental_key, request.last_value
        return None, lambda row: row.get(key) is not None and _after(row[key], last, request.inclusive)


def _after(value: Any, last: Any, inclusive: bool) -> bool:
    return value >= last if inclusive else value > last


def _extract_record(record: Dict[str, Any], columns: List[SourceColumn]) -> Row:
    """One file record (a JSON object or a CSV row, + _file metadata) → a row: source_path, parsed as its type"""
    return {col.name: parse(col.type, _dig(record, col.source_path or col.name)) for col in columns}


def _dig(record: Any, path: str) -> Any:
    """Follow a dotted path (fields.status.name); None if any step is missing"""
    value = record
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value
