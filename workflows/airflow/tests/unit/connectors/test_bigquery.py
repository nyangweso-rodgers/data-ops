"""include/connectors/bigquery/: SQL, append-only loads and the staged replace, against a fake client."""

from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from google.api_core.exceptions import NotFound

from include.connectors.base import ConnectorError, ConnParams, Endpoint, ReadRequest, TableDriftError
from include.connectors.bigquery import client as bq_client
from include.connectors.bigquery import extract, load
from include.models import SourceColumn, TableSchema, TargetColumn

SCHEMA = TableSchema([], [TargetColumn("id", "INT64", nullable=False), TargetColumn("amount", "NUMERIC"),
                          TargetColumn("updated_at", "TIMESTAMP")])


class FakeJob:
    errors = None

    def result(self):
        return None


class FakeClient:
    project, location = "proj", "EU"

    def __init__(self, existing=(("id", "INTEGER"), ("amount", "NUMERIC")), datasets=("proj.sales", "other.sales"),
                 tables=()):
        self.sql, self.loads, self.closed, self.existing = [], [], False, list(existing)  # (name, field_type[, mode])
        self.datasets, self.tables, self.created_datasets = set(datasets), set(tables), []

    def get_dataset(self, dataset_id):
        if dataset_id not in self.datasets:
            raise NotFound(dataset_id)

    def create_dataset(self, dataset, exists_ok):
        self.created_datasets.append((f"{dataset.project}.{dataset.dataset_id}", dataset.location, exists_ok))

    def query(self, sql, job_config=None):
        self.sql.append(sql)
        for prefix in ("CREATE TABLE IF NOT EXISTS `", "CREATE OR REPLACE TABLE `"):
            if sql.startswith(prefix):
                self.tables.add(sql[len(prefix):].split("`")[0])
        return FakeJob()

    def get_table(self, table_id):
        from google.cloud.bigquery import SchemaField  # Real fields - LoadJobConfig validates them

        if table_id not in self.tables:
            raise NotFound(table_id)
        return SimpleNamespace(schema=[SchemaField(*field) for field in self.existing])

    def load_table_from_json(self, rows, table_id, job_config):
        self.loads.append((table_id, rows))
        return FakeJob()

    def close(self):
        self.closed = True


@pytest.fixture
def client(monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(load, "connect", lambda conn, project=None: fake)
    return fake


def test_select_binds_watermark_and_needs_dataset():
    cols = [SourceColumn("id", "id"), SourceColumn("updated_at", "updated_at")]
    since = datetime(2026, 1, 1, tzinfo=timezone.utc)
    sql, value = extract.build_select(
        ReadRequest(Endpoint(None, "sales", "orders"), cols, 100, incremental_key="updated_at", last_value=since),
        "proj"
    )
    assert sql == "SELECT `id`, `updated_at` FROM `proj.sales.orders` WHERE `updated_at` >= @last_value"
    assert value == since
    with pytest.raises(ConnectorError, match="needs a dataset"):
        extract.build_select(ReadRequest(Endpoint(None, None, "orders"), cols, 100), "proj")


@pytest.mark.parametrize("value, expected", [
    (True, "BOOL"), (3, "INT64"), (1.5, "FLOAT64"), (Decimal("1"), "BIGNUMERIC"), ("x", "STRING"),
    (datetime(2026, 1, 1, tzinfo=timezone.utc), "TIMESTAMP"), (datetime(2026, 1, 1), "DATETIME"),
    (date(2026, 1, 1), "DATE"),
])
def test_param_type(value, expected):
    assert extract.param_type(value) == expected


def test_json_rows_are_load_safe():
    row = {"id": 1, "amount": Decimal("1.10"), "updated_at": datetime(2026, 1, 2, tzinfo=timezone.utc)}
    assert load.to_json_rows([row], ["id", "amount", "updated_at"]) == [
        {"id": 1, "amount": "1.10", "updated_at": "2026-01-02T00:00:00+00:00"}]


def test_upsert_is_rejected_warehouses_are_append_only(client):
    with pytest.raises(ConnectorError, match=r"supports \['append', 'replace'\], not 'upsert'"):
        load.BigQuerySink(ConnParams()).prepare(Endpoint(None, "sales", "orders"), SCHEMA, "upsert", ["id"])
    assert client.sql == []  # Refused before any DDL


def test_append_loads_straight_into_the_target(client):
    with load.BigQuerySink(ConnParams()) as sink:
        sink.prepare(Endpoint(None, "sales", "orders", options={"cluster_by": ["id"]}), SCHEMA, "append", [])
        sink.write([{"id": 1}, {"id": 2}])
        sink.write([{"id": 1}])  # A key synced again is a new row - latest per key is BI's query
        sink.finalize(True)

    create, alter = client.sql[0], client.sql[1]
    assert create.startswith("CREATE TABLE IF NOT EXISTS `proj.sales.orders`") and "CLUSTER BY `id`" in create
    assert alter == "ALTER TABLE `proj.sales.orders` ADD COLUMN IF NOT EXISTS `updated_at` TIMESTAMP"
    assert [t for t, _ in client.loads] == ["proj.sales.orders"] * 2
    assert len(client.sql) == 2  # No stage, no MERGE, nothing at finalize
    assert client.closed


def test_replace_failure_only_drops_stage(client):
    sink = load.BigQuerySink(ConnParams())
    sink.prepare(Endpoint("other", "sales", "orders"), SCHEMA, "replace", [])
    sink.finalize(False)
    assert not any("DELETE FROM" in s for s in client.sql)
    assert client.sql[-1] == "DROP TABLE IF EXISTS `other.sales.orders__dataflow_stage`"


def test_create_table_only_if_missing(client):
    sink = load.BigQuerySink(ConnParams())
    sink.prepare(Endpoint(None, "sales", "orders"), SCHEMA, "append", [])  # Creates it
    assert sink.table_exists()
    assert sink.create_table(SCHEMA, {}) is False  # Exists now - left as is
    assert sum(s.startswith("CREATE TABLE") for s in client.sql) == 1


def test_add_columns_adds_only_the_new_ones(client):
    client.tables.add("proj.sales.orders")
    sink = load.BigQuerySink(ConnParams())
    sink.prepare(Endpoint(None, "sales", "orders"), SCHEMA, "append", [])
    assert client.sql == ["ALTER TABLE `proj.sales.orders` ADD COLUMN IF NOT EXISTS `updated_at` TIMESTAMP"]
    assert sink.add_columns(SCHEMA) == ["updated_at"]


@pytest.mark.parametrize("dataset, created", [("sales", False), ("finance", True)])
def test_create_schema_makes_the_dataset_in_the_connections_location(client, dataset, created):
    assert bq_client.create_schema(client, "proj", dataset) is created
    assert client.created_datasets == ([(f"proj.{dataset}", "EU", True)] if created else [])


def test_replace_success_is_one_transaction():
    sql = load.build_replace("`p.d.t`", "`p.d.s`", ["id"])
    assert sql.startswith("BEGIN TRANSACTION;") and "DELETE FROM `p.d.t` WHERE TRUE;" in sql
    assert sql.endswith("COMMIT TRANSACTION;")


def test_prefixed_airflow_extra_is_read():
    conn = ConnParams(extra={"extra__google_cloud_platform__project": "p1"})
    assert bq_client.option(conn, "project") == "p1"


def test_an_existing_table_that_matches_passes_whatever_the_spelling(client):
    """The API's INTEGER / BOOLEAN / REPEATED, the contract's INT64 / BOOL / ARRAY<>"""
    client.tables.add("proj.sales.orders")
    client.existing = [("id", "INTEGER"), ("ok", "BOOLEAN"), ("tags", "STRING", "REPEATED")]
    schema = TableSchema([], [TargetColumn("id", "INT64", nullable=False), TargetColumn("ok", "BOOL"),
                              TargetColumn("tags", "ARRAY<STRING>")])
    load.BigQuerySink(ConnParams()).prepare(Endpoint(None, "sales", "orders"), schema, "append", [])
    assert client.sql == []  # Nothing to add


@pytest.mark.parametrize("existing, problem", [
    ([("id", "STRING"), ("amount", "NUMERIC")], "column 'id' is STRING in the table, INT64 in the contract"),
    ([("id", "INTEGER"), ("amount", "NUMERIC"), ("old", "STRING")], r"renamed or removed\): \['old'\]"),
])
def test_a_drifted_table_fails_before_anything_changes(client, existing, problem):
    client.tables.add("proj.sales.orders")
    client.existing = existing
    with pytest.raises(TableDriftError, match=problem):
        load.BigQuerySink(ConnParams()).prepare(Endpoint(None, "sales", "orders"), SCHEMA, "append", [])
    assert client.sql == []


def test_numeric_precision_is_part_of_the_type():
    from google.cloud.bigquery import SchemaField

    assert load.field_type(SchemaField("a", "NUMERIC", precision=10, scale=0)) == load.bigquery_type("NUMERIC(10, 0)")
    assert load.bigquery_type("numeric(10, 0)") != load.bigquery_type("NUMERIC(20, 0)")


def test_drop_table_deletes_the_table_and_its_stage(client):
    client.tables.add("proj.sales.orders")
    deleted = []
    client.delete_table = lambda table_id, not_found_ok: deleted.append((table_id, not_found_ok))
    assert load.BigQuerySink(ConnParams()).drop_table(Endpoint(None, "sales", "orders"), dry_run=False) is True
    assert deleted == [("proj.sales.orders", True), ("proj.sales.orders__dataflow_stage", True)]
