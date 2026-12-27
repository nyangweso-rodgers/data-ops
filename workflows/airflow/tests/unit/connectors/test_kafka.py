"""Kafka bounded read / offset commit and the producer sink against fake confluent-kafka clients."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

pytest.importorskip("confluent_kafka")
from confluent_kafka import TopicPartition  # noqa: E402

from include.connectors.base import ConnectorError, ConnParams, Endpoint, ReadRequest  # noqa: E402
from include.connectors.kafka import client as kafka_client  # noqa: E402
from include.connectors.kafka import extract, load  # noqa: E402
from include.loaders.schema import SourceColumn, TableSchema, TargetColumn  # noqa: E402


class Msg:
    def __init__(self, partition, offset, value, key=b"k"):
        self._p, self._o, self._v, self._k = partition, offset, value, key

    def error(self):
        return None

    def topic(self):
        return "orders"

    def partition(self):
        return self._p

    def offset(self):
        return self._o

    def value(self):
        return None if self._v is None else json.dumps(self._v).encode()

    def key(self):
        return self._k

    def timestamp(self):
        return (1, 1767225600000)  # CreateTime, 2026-01-01T00:00:00Z


class FakeConsumer:
    """Two partitions: p0 committed at 1, end 3; p1 never committed, low 0, end 2. Plus one message past the end."""

    def __init__(self):
        self.queue = [[Msg(0, 1, {"id": 1}), Msg(1, 0, {"id": 10}), Msg(0, 2, None)],
                      [Msg(1, 1, {"id": 11}), Msg(1, 2, {"id": 12})]]
        self.positions, self.committed_offsets, self.assigned, self.paused = {}, None, None, []

    def list_topics(self, topic, timeout):
        return SimpleNamespace(topics={topic: SimpleNamespace(error=None, partitions={0: None, 1: None})})

    def committed(self, partitions, timeout):
        return [TopicPartition("orders", 0, 1), TopicPartition("orders", 1, -1001)]

    def get_watermark_offsets(self, tp, timeout):
        return (0, 3) if tp.partition == 0 else (0, 2)

    def assign(self, partitions):
        self.assigned = {tp.partition: tp.offset for tp in partitions}

    def consume(self, num_messages, timeout):
        batch = self.queue.pop(0) if self.queue else []
        for m in batch:
            self.positions[m.partition()] = m.offset() + 1
        return batch

    def position(self, partitions):
        return [TopicPartition("orders", tp.partition, self.positions.get(tp.partition, -1001)) for tp in partitions]

    def pause(self, partitions):
        self.paused += [tp.partition for tp in partitions]

    def commit(self, offsets, asynchronous):
        self.committed_offsets = {tp.partition: tp.offset for tp in offsets}

    def close(self):
        pass


COLS = [SourceColumn("id", "id"), SourceColumn("partition", "partition", source_path="_kafka.partition"),
        SourceColumn("ts", "ts", source_path="_kafka.timestamp")]
OPTIONS = {"group_id": "dataflow-test", "format": "json", "start": "earliest", "poll_timeout": 0, "max_idle_polls": 2}


@pytest.fixture
def consumer(monkeypatch):
    fake = FakeConsumer()
    monkeypatch.setattr(extract, "make_consumer", lambda conn, group_id, **kw: fake)
    return fake


def test_bounded_read_commits_only_on_commit(consumer):
    source = extract.KafkaSource(ConnParams())
    rows = [r for b in source.read(ReadRequest(Endpoint(None, None, "orders", options=OPTIONS), COLS, 100)) for r in b]

    assert consumer.assigned == {0: 1, 1: 0}
    assert [r["id"] for r in rows] == [1, 10, 11]  # Tombstone skipped; offset 2 of p1 is past the end
    assert rows[0]["partition"] == 0 and rows[0]["ts"].isoformat() == "2026-01-01T00:00:00+00:00"
    assert consumer.committed_offsets is None
    source.commit()
    assert consumer.committed_offsets == {0: 3, 1: 2}


def test_incremental_key_and_format_rejected(consumer):
    source = extract.KafkaSource(ConnParams())
    with pytest.raises(ConnectorError, match="remove incremental_key"):
        list(source.read(ReadRequest(Endpoint(None, None, "orders", options=OPTIONS), COLS, 100, incremental_key="id")))
    with pytest.raises(ConnectorError, match="format must be 'json'"):
        list(source.read(ReadRequest(Endpoint(None, None, "orders", options={**OPTIONS, "format": "avro"}), COLS, 100)))


def test_client_config_shortcuts():
    cfg = kafka_client.config(ConnParams(host="broker", port=9092, login="u", password="p",
                                         extra={"ssl.ca.location": "/ca.pem", "note": "ignored"}))
    assert cfg["bootstrap.servers"] == "broker:9092" and cfg["sasl.username"] == "u"
    assert cfg["security.protocol"] == "SASL_SSL" and cfg["ssl.ca.location"] == "/ca.pem" and "note" not in cfg
    with pytest.raises(ConnectorError, match="bootstrap.servers"):
        kafka_client.config(ConnParams())


def test_client_id_is_the_session_label():
    broker = ConnParams(host="broker", port=9092)
    assert kafka_client.config(broker)["client.id"] == "dataflow"  # Outside a task
    labelled = replace(broker, session_label="airflow:etl_topic_to_postgres__daily.orders")
    assert kafka_client.config(labelled)["client.id"] == "airflow:etl_topic_to_postgres__daily.orders"
    pinned = replace(labelled, extra={"client.id": "billing-etl"})
    assert kafka_client.config(pinned)["client.id"] == "billing-etl"  # The connection's own wins


class FakeProducer:
    def __init__(self, fail=False):
        self.sent, self.pending, self.fail = [], [], fail

    def list_topics(self, timeout):
        return SimpleNamespace(topics={"orders_out": None})

    def produce(self, topic, value, key, on_delivery):
        self.sent.append((topic, key, json.loads(value)))
        self.pending.append(on_delivery)

    def poll(self, timeout):
        return 0

    def flush(self, timeout):
        for callback in self.pending:
            callback("broker down" if self.fail else None, None)
        self.pending = []
        return 0


SCHEMA = TableSchema([], [TargetColumn("id", "int"), TargetColumn("region", "string")])


def test_sink_keys_by_primary_key(monkeypatch):
    producer = FakeProducer()
    monkeypatch.setattr(load, "make_producer", lambda conn: producer)
    with load.KafkaSink(ConnParams()) as sink:
        sink.prepare(Endpoint(None, None, "orders_out"), SCHEMA, "upsert", ["id", "region"])
        assert sink.write([{"id": 1, "region": "ke"}]) == 1
        sink.finalize(True)
    assert producer.sent == [("orders_out", b'[1, "ke"]', {"id": 1, "region": "ke"})]
    assert load.message_key({"id": "abc"}, ["id"]) == b"abc"


def test_sink_raises_on_delivery_errors_and_missing_topic(monkeypatch):
    monkeypatch.setattr(load, "make_producer", lambda conn: FakeProducer(fail=True))
    sink = load.KafkaSink(ConnParams())
    with pytest.raises(ConnectorError, match="does not exist"):
        sink.prepare(Endpoint(None, None, "missing"), SCHEMA, "append", [])
    sink.prepare(Endpoint(None, None, "orders_out"), SCHEMA, "append", [])
    with pytest.raises(ConnectorError, match="1 messages failed"):
        sink.write([{"id": 1}])
    with pytest.raises(ConnectorError, match="can't replace"):
        sink.prepare(Endpoint(None, None, "orders_out"), SCHEMA, "replace", [])
