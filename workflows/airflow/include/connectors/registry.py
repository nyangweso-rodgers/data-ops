# include/connectors/registry.py
"""
Connector name (as used in configs) → class.

Sources live in <system>/extract.py, sinks in <system>/load.py. Imports are lazy so a DAG that only touches Postgres never imports the MySQL driver.
Adding a connector = one entry here + its package; every existing source/sink can then pair with it.
"""

from importlib import import_module
from typing import Dict, Type

from include.connectors.base import (
    ConnectorValidationError,
    SinkConnector,
    SourceConnector,
)

SOURCES: Dict[str, str] = {
    "bigquery": "include.connectors.bigquery.extract:BigQuerySource",
    "ccs": "include.connectors.apis.ccs.extract:CcsSource",
    "clickhouse": "include.connectors.clickhouse.extract:ClickHouseSource",
    "jira": "include.connectors.apis.jira.extract:JiraSource",
    "kafka": "include.connectors.kafka.extract:KafkaSource",
    "mysql": "include.connectors.mysql.extract:MySQLSource",
    "postgres": "include.connectors.postgres.extract:PostgresSource",
    "quotes": "include.connectors.apis.quotes.extract:QuotesSource",
    "restcountries": "include.connectors.apis.restcountries.extract:RestCountriesSource",
    "s3": "include.connectors.s3.extract:S3Source",
    "worldbank": "include.connectors.apis.worldbank.extract:WorldBankSource",
}

SINKS: Dict[str, str] = {
    "bigquery": "include.connectors.bigquery.load:BigQuerySink",
    "clickhouse": "include.connectors.clickhouse.load:ClickHouseSink",
    "kafka": "include.connectors.kafka.load:KafkaSink",
    "mysql": "include.connectors.mysql.load:MySQLSink",
    "postgres": "include.connectors.postgres.load:PostgresSink",
    "s3": "include.connectors.s3.load:S3Sink",
}


def source_class(name: str) -> Type[SourceConnector]:
    return _load(SOURCES, name, "source")


def sink_class(name: str) -> Type[SinkConnector]:
    return _load(SINKS, name, "sink")


def _load(registry: Dict[str, str], name: str, kind: str):
    if name not in registry:
        raise ConnectorValidationError(
            f"No {kind} connector '{name}'. Available: {sorted(registry)}"
        )
    module, cls = registry[name].split(":")
    return getattr(import_module(module), cls)
