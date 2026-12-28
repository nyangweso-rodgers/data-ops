# include/connectors/kafka/client.py
"""
Kafka connectivity (confluent-kafka / librdkafka).

Connection: an Airflow kafka connection, whose extra IS the librdkafka config
({"bootstrap.servers": "...", "security.protocol": "SASL_SSL", ...}) - every
dotted key in extra is passed through. Shortcuts for a generic connection:
host[:port] (or extra.bootstrap_servers) → bootstrap.servers, and login /
password → SASL PLAIN over SASL_SSL unless extra says otherwise.

client.id is the session label (airflow:<dag_id>.<task_id> in a task - see ConnParams.label),
so broker logs, metrics and quotas name the task. A client.id in the connection extra wins.
"""

from typing import Any, Dict

from include.connectors.base import ConnectorValidationError, ConnParams


def config(conn: ConnParams, **overrides: Any) -> Dict[str, Any]:
    cfg: Dict[str, Any] = {k: v for k, v in conn.extra.items() if "." in k}
    if "bootstrap.servers" not in cfg:
        servers = conn.extra.get("bootstrap_servers")
        if not servers and conn.host:
            servers = conn.host if ":" in conn.host or not conn.port else f"{conn.host}:{conn.port}"
        if not servers:
            raise ConnectorValidationError(
                "Kafka: no bootstrap.servers - set it in the connection extra (or host:port)")
        cfg["bootstrap.servers"] = servers
    if conn.login and "sasl.username" not in cfg:
        cfg["sasl.username"] = conn.login
        cfg["sasl.password"] = conn.password or ""
        cfg.setdefault("security.protocol", "SASL_SSL")
        cfg.setdefault("sasl.mechanism", "PLAIN")
    cfg.setdefault("client.id", conn.label())
    cfg.update(overrides)
    return cfg


def consumer(conn: ConnParams, group_id: str, **overrides: Any):
    from confluent_kafka import Consumer  # Lazy: only tasks that use Kafka need the driver

    return Consumer(config(conn, **{
        "group.id": group_id,
        "enable.auto.commit": False,  # Offsets are committed by the runner, after the sink succeeds
        "enable.auto.offset.store": False,
        **overrides,
    }))


def producer(conn: ConnParams, **overrides: Any):
    from confluent_kafka import Producer

    return Producer(config(conn, **{"enable.idempotence": True, "acks": "all", **overrides}))
