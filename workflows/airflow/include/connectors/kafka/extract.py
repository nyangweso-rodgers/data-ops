# include/connectors/kafka/extract.py
"""
Kafka source: a bounded read of one topic (the config's table `name`).

Each run reads from the consumer group's committed offsets up to the end
offsets seen when the run starts, then stops - a batch job, not a stream.
Offsets are committed in commit(), which the runner calls only after the sink
finalized successfully: a failed run re-reads the same messages (at-least-once -
pair with upsert, or a sink that tolerates duplicates).

Progress lives in the consumer group, so incremental_key must NOT be set.

source_options:
    group_id:     consumer group - REQUIRED (or group.id in the connection extra)
    format:       json (message value is a JSON object) - REQUIRED; the only format
    start:        earliest | latest - where a group with no committed offset starts - REQUIRED
    poll_timeout: seconds per poll - REQUIRED
    max_idle_polls: empty polls in a row before giving up on reaching the end - REQUIRED

source_path can point at message metadata: _kafka.key, _kafka.partition,
_kafka.offset, _kafka.timestamp (a UTC datetime), _kafka.topic.
Tombstones (null values) are skipped.
"""

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional

from include.connectors.base import (
    ConnectorConnectionError,
    ConnectorValidationError,
    ReadRequest,
    SourceConnector,
)
from include.connectors.kafka.client import consumer as make_consumer
from include.models import Row, SourceColumn
from include.parsers import parse

logger = logging.getLogger(__name__)

METADATA_TIMEOUT = 30


def message_record(msg) -> Optional[Dict[str, Any]]:
    """Message → raw record: the JSON value plus _kafka metadata; None for a tombstone"""
    value = msg.value()
    if value is None:
        return None
    try:
        record = json.loads(value)
    except (ValueError, UnicodeDecodeError) as e:
        raise ConnectorValidationError(
            f"Kafka: {msg.topic()}[{msg.partition()}]@{msg.offset()} is not JSON: {e}") from e
    if not isinstance(record, dict):
        raise ConnectorValidationError(f"Kafka: {msg.topic()}[{msg.partition()}]@{msg.offset()} is not a JSON object")

    ts_type, ts_ms = msg.timestamp()
    key = msg.key()
    record["_kafka"] = {
        "topic": msg.topic(),
        "partition": msg.partition(),
        "offset": msg.offset(),
        "timestamp": datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc) if ts_type and ts_ms >= 0 else None,
        "key": key.decode("utf-8", errors="replace") if isinstance(key, bytes) else key,
    }
    return record


class KafkaSource(SourceConnector):
    def __init__(self, conn):
        super().__init__(conn)
        self._consumer = None
        self._topic = ""
        self._next_offsets: Dict[int, int] = {}  # partition → next offset to commit

    def read(self, request: ReadRequest) -> Iterator[List[Row]]:
        options = request.endpoint.options
        if request.incremental_key:
            raise ConnectorValidationError(
                "Kafka sources track progress with consumer-group offsets - remove incremental_key")
        if options.get("format") != "json":
            raise ConnectorValidationError(
                f"Kafka: source_options.format must be 'json', got {options.get('format')!r}")
        group_id = options.get("group_id") or self.conn.extra.get("group.id")
        if not group_id:
            raise ConnectorValidationError("Kafka: source_options.group_id is required")
        start = request.endpoint.require_option("start", "Kafka")
        if start not in ("earliest", "latest"):
            raise ConnectorValidationError(f"Kafka: source_options.start must be earliest or latest, got {start!r}")

        self._topic = request.endpoint.table
        self._consumer = make_consumer(self.conn, group_id, **{"enable.partition.eof": False})
        ends = self._assign(start)
        if not ends:
            logger.info("Kafka: %s has no new messages for group %s", self._topic, group_id)
            return

        poll_timeout = float(request.endpoint.require_option("poll_timeout", "Kafka"))
        max_idle = int(request.endpoint.require_option("max_idle_polls", "Kafka"))
        idle = 0
        batch: List[Row] = []
        skipped = 0
        while ends:
            messages = self._consumer.consume(num_messages=min(request.batch_size, 10000), timeout=poll_timeout)
            progressed = False
            for msg in messages:
                if msg.error():
                    raise ConnectorConnectionError(f"Kafka: {msg.error()}")
                partition, offset = msg.partition(), msg.offset()
                if partition not in ends or offset >= ends[partition]:
                    continue  # Past this run's end offset - next run's data
                progressed = True
                self._next_offsets[partition] = offset + 1
                record = message_record(msg)
                if record is None:
                    skipped += 1
                else:
                    batch.append(_extract_json(record, request.columns))
                if offset + 1 >= ends[partition]:
                    self._finish(ends, partition)
            # Transaction markers / compaction gaps: the last offset may never be delivered
            for tp in (self._consumer.position([_tp(self._topic, p) for p in list(ends)]) if ends else []):
                end = ends.get(tp.partition)
                if end is not None and tp.offset >= end:
                    self._next_offsets[tp.partition] = end  # Commit past the markers too
                    self._finish(ends, tp.partition)
                    progressed = True

            if len(batch) >= request.batch_size or (batch and not ends):
                yield batch
                batch = []
            idle = 0 if progressed else idle + 1
            if idle >= max_idle and ends:
                raise ConnectorConnectionError(
                    f"Kafka: no progress after {idle} polls; partitions {sorted(ends)} not at their end offsets"
                )
        if batch:
            yield batch
        if skipped:
            logger.info("Kafka: skipped %d tombstones", skipped)

    def commit(self) -> None:
        if self._consumer is None or not self._next_offsets:
            return
        offsets = [_tp(self._topic, p, o) for p, o in sorted(self._next_offsets.items())]
        self._consumer.commit(offsets=offsets, asynchronous=False)
        logger.info("Kafka: committed %s", {p: o for p, o in sorted(self._next_offsets.items())})

    def close(self) -> None:
        if self._consumer is not None:
            self._consumer.close()
            self._consumer = None

    def _assign(self, start: str) -> Dict[int, int]:
        """Assign every partition with unread messages; return {partition: end offset at start of run}"""
        metadata = self._consumer.list_topics(self._topic, timeout=METADATA_TIMEOUT)
        topic = metadata.topics.get(self._topic)
        if topic is None or topic.error is not None or not topic.partitions:
            raise ConnectorValidationError(f"Kafka: topic {self._topic!r} not found ({getattr(topic, 'error', None)})")

        partitions = [_tp(self._topic, p) for p in sorted(topic.partitions)]
        committed = self._consumer.committed(partitions, timeout=METADATA_TIMEOUT)
        ends: Dict[int, int] = {}
        assignment = []
        for tp in committed:
            low, high = self._consumer.get_watermark_offsets(
                _tp(self._topic, tp.partition), timeout=METADATA_TIMEOUT
            )
            if tp.offset >= 0:
                begin = max(tp.offset, low)  # Committed offset may have aged out of retention
            else:
                begin = low if start == "earliest" else high
            if begin < high:
                ends[tp.partition] = high
                assignment.append(_tp(self._topic, tp.partition, begin))
        if assignment:
            self._consumer.assign(assignment)
            logger.info("Kafka: reading %s up to %s", {tp.partition: tp.offset for tp in assignment}, ends)
        return ends

    def _finish(self, ends: Dict[int, int], partition: int) -> None:
        if ends.pop(partition, None) is not None:
            self._consumer.pause([_tp(self._topic, partition)])  # Stop fetching past the end


def _tp(topic: str, partition: int, offset: Optional[int] = None):
    from confluent_kafka import TopicPartition  # Lazy, like the driver everywhere else

    return TopicPartition(topic, partition) if offset is None else TopicPartition(topic, partition, offset)


def _extract_json(record: Dict[str, Any], columns: List[SourceColumn]) -> Row:
    """One message (its JSON value + _kafka metadata) → a row: each column's source_path, parsed as its type"""
    return {col.name: parse(col.type, _dig(record, col.source_path or col.name)) for col in columns}


def _dig(record: Any, path: str) -> Any:
    """Follow a dotted path (fields.status.name); None if any step is missing"""
    value = record
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value
