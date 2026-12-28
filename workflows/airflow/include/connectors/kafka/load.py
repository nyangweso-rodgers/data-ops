# include/connectors/kafka/load.py
"""
Kafka sink: each row becomes one JSON message on the topic (destination_table).

    append  - messages with no key, or keyed by primary_key when one is set
    upsert  - messages keyed by primary_key (a single column's value, or a JSON
              array for a composite key); on a compacted topic, the latest
              message per key is the current row
    replace - not supported (a topic can't be emptied atomically)

The topic must already exist - partitions, replication and cleanup.policy are
the topic's contract, not this connector's. The producer is idempotent with
acks=all, and every batch is flushed and its delivery reports checked before
write() returns. A failed run can't take messages back: consumers must
tolerate re-delivery (they get it anyway, at-least-once).
"""

import base64
import json
import logging
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, List, Optional

from include.connectors.base import (
    ConnectorConnectionError,
    ConnectorValidationError,
    ConnParams,
    Endpoint,
    SinkConnector,
    WriteMode,
)
from include.connectors.kafka.client import producer as make_producer
from include.models import Row, TableSchema

logger = logging.getLogger(__name__)

METADATA_TIMEOUT = 30
FLUSH_TIMEOUT = 120


def message_key(row: Row, primary_key: List[str]) -> Optional[bytes]:
    if not primary_key:
        return None
    values = [row.get(k) for k in primary_key]
    if len(values) == 1:
        value = values[0]
        return (value if isinstance(value, str) else json.dumps(value, default=_json_default)).encode("utf-8")
    return json.dumps(values, default=_json_default).encode("utf-8")


def message_value(row: Row, columns: List[str]) -> bytes:
    return json.dumps({c: row.get(c) for c in columns}, default=_json_default).encode("utf-8")


class KafkaSink(SinkConnector):
    def __init__(self, conn: ConnParams):
        super().__init__(conn)
        self._producer = None
        self._topic = ""
        self._columns: List[str] = []
        self._primary_key: List[str] = []
        self._errors: List[Any] = []

    def prepare(self, endpoint: Endpoint, schema: TableSchema, mode: WriteMode, primary_key: List[str]) -> None:
        if mode == "replace":
            raise ConnectorValidationError("Kafka sink can't replace a topic - use append or upsert")
        if mode == "upsert" and not primary_key:
            raise ConnectorValidationError("upsert needs a primary_key (it becomes the message key)")

        self._producer = make_producer(self.conn)
        self._topic = endpoint.table
        topics = self._producer.list_topics(timeout=METADATA_TIMEOUT).topics  # All topics: never auto-creates
        if self._topic not in topics:
            raise ConnectorValidationError(f"Kafka: topic {self._topic!r} does not exist - create it first")
        self._columns = [c.name for c in schema.target_columns]
        self._primary_key = primary_key
        logger.info("Prepared topic %s (mode=%s, key=%s)", self._topic, mode, primary_key or "none")

    def write(self, rows: List[Row]) -> int:
        if not rows:
            return 0
        self._errors = []
        for row in rows:
            key, value = message_key(row, self._primary_key), message_value(row, self._columns)
            while True:
                try:
                    self._producer.produce(self._topic, value=value, key=key, on_delivery=self._on_delivery)
                    break
                except BufferError:  # Local queue full - let deliveries drain, then retry
                    self._producer.poll(1)
            self._producer.poll(0)
        self._flush()
        return len(rows)

    def finalize(self, success: bool) -> None:
        if self._producer is not None and success:
            self._flush()

    def close(self) -> None:
        if self._producer is not None:
            self._producer.flush(FLUSH_TIMEOUT)
            self._producer = None

    def _flush(self) -> None:
        remaining = self._producer.flush(FLUSH_TIMEOUT)
        if remaining:
            raise ConnectorConnectionError(f"Kafka: {remaining} messages not delivered within {FLUSH_TIMEOUT}s")
        if self._errors:
            raise ConnectorConnectionError(f"Kafka: {len(self._errors)} messages failed, e.g. {self._errors[0]}")

    def _on_delivery(self, err, msg) -> None:
        if err is not None:
            self._errors.append(err)


def _json_default(value: Any) -> Any:
    """json.dumps(default=...) for message keys and values: datetime → ISO, Decimal → exact string, bytes → base64"""
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)  # str, not float - keeps precision
    if isinstance(value, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, (set, frozenset, tuple)):
        return list(value)
    raise TypeError(f"{type(value).__name__} is not JSON serializable")
