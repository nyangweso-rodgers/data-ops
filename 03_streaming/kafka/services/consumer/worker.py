"""Keep one MySQL table in sync with one topic, as its contract says.

    collect a batch -> decode (Schema Registry) -> keep the latest message per key
    -> convert to the contract's types -> write in one transaction -> save the position in Kafka

The position is saved only after MySQL commits. After a crash the last batch is read again, which
is harmless: rows are upserted by key. A message that can't be read or doesn't fit the contract
stops this worker with its topic, partition and offset, and stays unread: nothing is skipped.
"""

import logging
import os
import threading
import time

from confluent_kafka import Consumer, KafkaException, TopicPartition
from confluent_kafka.schema_registry import SchemaRegistryClient

from contract import Contract, ContractError
from convert import to_row
from decode import DECODERS
from mysql_sink import MySQLSink

POLL_SECONDS = 1  # how often a waiting worker checks whether it has to stop


class Worker:
    def __init__(self, contract: Contract, stopping: threading.Event):
        self.contract = contract
        self.stopping = stopping
        self.log = logging.getLogger(contract.name)
        self.batch = []

    def run(self) -> None:
        c = self.contract
        sink = MySQLSink(c, self.stopping, host=os.environ["MYSQL_SINK_HOST"], port=int(os.environ["MYSQL_SINK_PORT"]),
                         user=os.environ["MYSQL_SINK_USER"], password=os.environ["MYSQL_SINK_PASSWORD"])
        decode = DECODERS[c.format](SchemaRegistryClient({"url": os.environ["SCHEMA_REGISTRY_URL"]}), c.topic)
        consumer = Consumer({
            "bootstrap.servers": os.environ["KAFKA_BOOTSTRAP_SERVERS"],
            "group.id": c.group_id,
            "client.id": c.name,
            "auto.offset.reset": c.start,
            "enable.auto.commit": False,  # saved below, after MySQL commits
        })
        try:
            sink.prepare()
            consumer.subscribe([c.topic], on_revoke=self._discard, on_lost=self._discard)
            self.log.info("reading %s as %s into %s", c.topic, c.group_id, sink.target)
            while self._collect(consumer):
                latest = self._latest(decode)
                rows = [r for r in latest.values() if r is not None]
                deleted = [k for k, r in latest.items() if r is None]
                sink.write(rows, deleted)

                position = {msg.partition(): msg.offset() + 1 for msg in self.batch}  # the last one wins
                consumer.commit(offsets=[TopicPartition(c.topic, p, o) for p, o in position.items()],
                                asynchronous=False)
                self.log.info("%d messages: %d rows written, %d deletes; next offsets %s",
                              len(self.batch), len(rows), len(deleted), position)
        finally:
            consumer.close()
            sink.close()

    def _discard(self, *_) -> None:
        """Kafka is moving partitions between consumers: whoever gets them reads these messages again"""
        self.batch = []

    def _collect(self, consumer) -> bool:
        """Fill self.batch until it has batch_size messages or its first one is batch_wait_seconds old.
        False when the service is stopping: what was collected stays unread."""
        self.batch = []
        deadline = None
        while not self.stopping.is_set():
            left = POLL_SECONDS if deadline is None else min(POLL_SECONDS, deadline - time.monotonic())
            if len(self.batch) >= self.contract.batch_size or left <= 0:
                return True
            # One message at a time while empty, so the wait starts at the first message
            want = self.contract.batch_size - len(self.batch) if self.batch else 1
            messages = consumer.consume(want, timeout=left)
            for msg in messages:
                if msg.error():
                    raise KafkaException(msg.error())
            self.batch = self.batch + messages
            if not self.batch:
                deadline = None
            elif deadline is None:
                deadline = time.monotonic() + self.contract.batch_wait_seconds
        return False

    def _latest(self, decode) -> dict[str, tuple | None]:
        """{key: row, or None for a delete}. Later messages replace earlier ones: a key is always in
        one partition, and a partition is read in order."""
        c = self.contract
        latest = {}
        for msg in self.batch:
            where = f"{msg.topic()} partition {msg.partition()} offset {msg.offset()}"
            try:
                if msg.key() is None:
                    raise ContractError("the message has no key")
                key = msg.key().decode("utf-8")
                value = decode(msg.value())
                row = None if value is None else to_row(value, c)
                if row is not None and row[c.columns.index(c.key)] != key:
                    raise ContractError(f"message key {key!r} isn't the row's {c.key.name}")
            except Exception as e:
                raise ContractError(f"can't use the message at {where}: {type(e).__name__}: {e}") from e
            latest[key] = row
        return latest
