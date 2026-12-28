"""ClickHouse SQL/DDL and the sink/source flows against a fake clickhouse-connect client."""

from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

from include.connectors.base import ConnectorError, ConnParams, Endpoint, ReadRequest, TableDriftError
from include.connectors.clickhouse import client as ch_client
from include.connectors.clickhouse import extract, load
from include.models import SourceColumn, TableSchema, TargetColumn

COLS = [SourceColumn("id", "id"), SourceColumn("updated_at", "updated_at")]
SCHEMA = TableSchema(COLS, [TargetColumn("id", "UInt64"), TargetColumn("updated_at", "DateTime64(3, 'UTC')"),
                            TargetColumn("_sync_at", "DateTime64(3, 'UTC')", auto_generated=True)])
OPTIONS = {"engine": "ReplacingMergeTree(updated_at)", "order_by": ["id"], "partition_by": None}


class FakeClient:
    def __init__(self, existing_columns=(("id", "UInt64"), ("updated_at", "DateTime64(3, 'UTC')")), blocks=(),
                 databases=("default", "db"), tables=(), sorting_key="id"):
        self.database = "default"
        self.commands, self.inserts, self.queries = [], [], []
        self.existing, self.blocks, self.closed = list(existing_columns), blocks, False  # system.columns (name, type)
        self.sorting_key = sorting_key  # system.tables.sorting_key of the existing table
        self.databases, self.tables = set(databases), set(tables)  # What exists: names / `db`.`t`

    def command(self, sql):
        self.commands.append(sql)
        if sql.startswith("EXISTS DATABASE "):
            return int(sql.split()[-1].strip("`") in self.databases)
        if sql.startswith("EXISTS TABLE "):
            return int(sql.split()[-1] in self.tables)
        if sql.startswith("CREATE TABLE IF NOT EXISTS "):
            self.tables.add(sql.split()[5])
        return None

    def query(self, sql, parameters=None):
        self.queries.append((sql, parameters))
        if "defaultValueOfTypeName" in sql:  # The server spells each type: Decimal(10,0) → Decimal(10, 0)
            return SimpleNamespace(result_rows=[tuple(t.replace(",", ", ").replace(",  ", ", ")
                                                      for t in parameters.values())])
        if "system.tables" in sql:
            return SimpleNamespace(result_rows=[(self.sorting_key,)])
        if "name, type" in sql:
            return SimpleNamespace(result_rows=list(self.existing))
        return SimpleNamespace(result_rows=[(name,) for name, _ in self.existing])

    def insert(self, table, data, column_names, database):
        self.inserts.append((database, table, column_names, data))

    @contextmanager
    def query_row_block_stream(self, sql, parameters=None):
        self.queries.append((sql, parameters))
        yield iter(self.blocks)

    def close(self):
        self.closed = True


@pytest.fixture
def client(monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(load, "connect", lambda conn, database=None: fake)
    monkeypatch.setattr(extract, "connect", lambda conn, database=None: fake)
    return fake


def test_select_escapes_percent_only_with_parameters():
    q = Endpoint(None, None, "x", query="SELECT * FROM t WHERE s LIKE 'a%'")
    sql, params = extract.build_select(ReadRequest(q, COLS, 100))
    assert "LIKE 'a%'" in sql and params is None

    request = ReadRequest(q, COLS, 100, incremental_key="updated_at", last_value=5, inclusive=False)
    sql, params = extract.build_select(request)
    assert "LIKE 'a%%'" in sql and sql.endswith("WHERE `updated_at` > %(last_value)s ORDER BY `updated_at`")
    assert params == {"last_value": 5}

    sql, _ = extract.build_select(ReadRequest(Endpoint("analytics", None, "orders"), COLS, 100))
    assert sql == "SELECT `id`, `updated_at` FROM `analytics`.`orders`"


def test_create_table_from_sink_options():
    options = {**OPTIONS, "partition_by": "toYYYYMM(updated_at)", "ttl": "updated_at + INTERVAL 1 YEAR",
               "settings": {"index_granularity": 8192}}
    ddl = load.build_create_table("db", "orders", SCHEMA, options)
    assert ddl == (
        "CREATE TABLE IF NOT EXISTS `db`.`orders` (\n    `id` UInt64,\n    `updated_at` DateTime64(3, 'UTC'),\n"
        "    `_sync_at` DateTime64(3, 'UTC')\n)\nENGINE = ReplacingMergeTree(updated_at)\n"
        "PARTITION BY toYYYYMM(updated_at)\nORDER BY (id)\nTTL updated_at + INTERVAL 1 YEAR\n"
        "SETTINGS index_granularity = 8192"
    )


def test_create_table_only_if_missing(client):
    sink = load.ClickHouseSink(ConnParams())
    sink.prepare(Endpoint("db", None, "orders", options=OPTIONS), SCHEMA, "append", [])  # Creates it
    assert sink.table_exists()
    assert sink.create_table(SCHEMA, OPTIONS) is False  # Exists now - left as is
    assert sum(c.startswith("CREATE TABLE") for c in client.commands) == 1


def test_add_columns_adds_only_the_new_ones(client):
    sink = load.ClickHouseSink(ConnParams())
    sink.prepare(Endpoint("db", None, "orders", options=OPTIONS), SCHEMA, "append", [])
    alter = "ALTER TABLE `db`.`orders` ADD COLUMN IF NOT EXISTS `_sync_at` DateTime64(3, 'UTC')"
    assert client.commands.count(alter) == 1  # id and updated_at were there already
    assert sink.add_columns(SCHEMA) == ["_sync_at"]


@pytest.mark.parametrize("name, flag, created", [("db", False, False), ("ccs", True, True)])
def test_create_database_only_if_missing(client, monkeypatch, name, flag, created):
    opened = []
    monkeypatch.setattr(ch_client, "connect", lambda conn, database=None: opened.append(database) or client)
    assert ch_client.create_database(ConnParams(host="ch", extra={"create_database": flag}), name) is created
    assert (f"CREATE DATABASE IF NOT EXISTS `{name}`" in client.commands) is created and client.closed
    assert opened == [None]  # The connection's own database (connections.yml) - no database named in code


def test_missing_database_without_the_flag_fails(client, monkeypatch):
    monkeypatch.setattr(ch_client, "connect", lambda conn, database=None: client)
    with pytest.raises(ConnectorError, match="database 'cs' doesn't exist on ch - .*create_database: true"):
        ch_client.create_database(ConnParams(host="ch"), "cs")


@pytest.mark.parametrize("flag", [False, True])
def test_sink_creates_the_database_only_on_connections_that_allow_it(client, monkeypatch, flag):
    created = []
    monkeypatch.setattr(load, "create_database", lambda conn, name: created.append(name))
    with load.ClickHouseSink(ConnParams(extra={"create_database": flag})) as sink:
        sink.prepare(Endpoint("ccs", None, "calls", options=OPTIONS), SCHEMA, "append", [])
    assert created == (["ccs"] if flag else [])


def test_sink_and_source_need_the_pipelines_database(client):
    sink = load.ClickHouseSink(ConnParams())
    with pytest.raises(ConnectorError, match="ClickHouse destination 'calls' names no database - set destination"):
        sink.prepare(Endpoint(None, None, "calls", options=OPTIONS), SCHEMA, "append", [])
    with pytest.raises(ConnectorError, match="ClickHouse source 't' names no database - set source.database"):
        list(extract.ClickHouseSource(ConnParams()).read(ReadRequest(Endpoint(None, None, "t"), COLS, 100)))


def test_upsert_requires_replacing_engine(client):
    sink = load.ClickHouseSink(ConnParams())
    with pytest.raises(ConnectorError, match="ReplacingMergeTree"):
        sink.prepare(Endpoint("db", None, "t", options={**OPTIONS, "engine": "MergeTree"}), SCHEMA, "upsert", ["id"])


def test_upsert_adds_missing_columns_and_inserts(client):
    with load.ClickHouseSink(ConnParams()) as sink:
        sink.prepare(Endpoint("db", None, "orders", options=OPTIONS), SCHEMA, "upsert", ["id"])
        assert sink.write([{"id": 1, "updated_at": "t", "_sync_at": "s"}]) == 1
        sink.finalize(True)
    assert any("ADD COLUMN IF NOT EXISTS `_sync_at`" in c for c in client.commands)
    assert not any("ADD COLUMN IF NOT EXISTS `id`" in c for c in client.commands)
    assert client.inserts == [("db", "orders", ["id", "updated_at", "_sync_at"], [[1, "t", "s"]])]
    assert client.closed


def test_replace_loads_stage_and_exchanges(client):
    sink = load.ClickHouseSink(ConnParams())
    sink.prepare(Endpoint("db", None, "orders", options=OPTIONS), SCHEMA, "replace", [])
    sink.write([{"id": 1}])
    sink.finalize(True)
    assert "CREATE TABLE `db`.`orders__dataflow_stage` AS `db`.`orders`" in client.commands
    assert client.inserts[0][1] == "orders__dataflow_stage"
    assert client.commands[-2:] == ["EXCHANGE TABLES `db`.`orders` AND `db`.`orders__dataflow_stage`",
                                    "DROP TABLE IF EXISTS `db`.`orders__dataflow_stage`"]


def test_replace_failure_drops_stage_without_exchange(client):
    sink = load.ClickHouseSink(ConnParams())
    sink.prepare(Endpoint("db", None, "orders", options=OPTIONS), SCHEMA, "replace", [])
    sink.finalize(False)
    assert not any(c.startswith("EXCHANGE") for c in client.commands)
    assert client.commands[-1] == "DROP TABLE IF EXISTS `db`.`orders__dataflow_stage`"


def test_source_rebatches_blocks(client):
    client.blocks = [[(1, "a"), (2, "b"), (3, "c")], [(4, "d")]]
    batches = list(extract.ClickHouseSource(ConnParams()).read(ReadRequest(Endpoint("db", None, "t"), COLS, 2)))
    assert [[r["id"] for r in b] for b in batches] == [[1, 2], [3, 4]]
    assert client.closed


# ----------------------------------------------------------------------------
# Connection config - every value from connections.yml, none defaulted
# ----------------------------------------------------------------------------

CONN = ConnParams(host="ch", port=8443, login="etl", password="pw", database="default", conn_id="ch_db",
                  extra={"connect_timeout": 30, "send_receive_timeout": 300, "secure": True})


def test_conn_config():
    assert ch_client.get_conn_config(CONN) == {
        "host": "ch", "port": 8443, "username": "etl", "password": "pw", "database": "default", "secure": True,
        "connect_timeout": 30, "send_receive_timeout": 300, "client_name": "dataflow",
    }  # Optional TLS settings left out are not passed
    assert ch_client.get_conn_config(CONN, "ccs")["database"] == "ccs"


@pytest.mark.parametrize("missing", ["port", "database", "connect_timeout", "send_receive_timeout", "secure"])
def test_conn_config_has_no_defaults(missing):
    conn = replace(CONN, **{missing: None}) if missing in ("port", "database") else \
        replace(CONN, extra={k: v for k, v in CONN.extra.items() if k != missing})
    with pytest.raises(ConnectorError, match=f"connection ch_db has no {missing} - set it in "
                                             "include/configs/_shared/connections.yml"):
        ch_client.get_conn_config(conn)


def test_client_name_is_the_session_label():
    label = "airflow:etl_ccs_to_clickhouse__daily_hourly.calls"
    assert ch_client.get_conn_config(replace(CONN, session_label=label))["client_name"] == label


def test_secure_false_is_kept():
    conn = replace(CONN, port=9000, extra={**CONN.extra, "secure": False})
    assert ch_client.get_conn_config(conn)["secure"] is False  # False is a value, not "missing"


def test_an_existing_table_that_matches_passes_whatever_the_spelling(monkeypatch):
    """Decimal(10,0) in the contract is Decimal(10, 0) in system.columns - the server spells both"""
    fake = FakeClient(existing_columns=(("id", "UInt64"), ("amount", "Decimal(10, 0)")), tables=("`db`.`orders`",))
    monkeypatch.setattr(load, "connect", lambda conn, database=None: fake)
    schema = TableSchema(COLS, [TargetColumn("id", "UInt64"), TargetColumn("amount", "Decimal(10,0)")])
    load.ClickHouseSink(ConnParams()).prepare(Endpoint("db", None, "orders", options=OPTIONS), schema, "append", [])
    assert not any(c.startswith("ALTER TABLE") for c in fake.commands)


@pytest.mark.parametrize("existing, sorting_key, problem", [
    ((("id", "UInt64"), ("updated_at", "String")), "id",
     "column 'updated_at' is String in the table, DateTime64[(]3, 'UTC'[)] in the contract"),
    ((("id", "UInt64"), ("updated_at", "DateTime64(3, 'UTC')"), ("old", "String")), "id",
     r"renamed or removed\): \['old'\]"),
    ((("id", "UInt64"), ("updated_at", "DateTime64(3, 'UTC')")), "id, updated_at",
     r"ORDER BY is \['id', 'updated_at'\] in the table, \['id'\] in the config"),
])
def test_a_drifted_table_fails_before_anything_changes(monkeypatch, existing, sorting_key, problem):
    fake = FakeClient(existing_columns=existing, tables=("`db`.`orders`",), sorting_key=sorting_key)
    monkeypatch.setattr(load, "connect", lambda conn, database=None: fake)
    with pytest.raises(TableDriftError, match=problem):
        load.ClickHouseSink(ConnParams()).prepare(Endpoint("db", None, "orders", options=OPTIONS), SCHEMA, "upsert",
                                                  ["id"])
    assert not any(c.startswith("ALTER TABLE") for c in fake.commands)


@pytest.mark.parametrize("expressions, key", [
    ("id", ("id",)), ("`id`, toDate(ts)", ("id", "toDate(ts)")), ("tuple()", ()), ("tuple(a, b)", ("a", "b")),
    ("cityHash64(a, b), c", ("cityHash64(a,b)", "c")),
])
def test_order_by_key(expressions, key):
    assert load.order_by_key(expressions) == key


def test_only_upserts_have_one_row_per_key_and_the_count_is_final(client):
    from datetime import datetime, timedelta, timezone

    sink = load.ClickHouseSink(ConnParams())
    sink.prepare(Endpoint("db", None, "orders", options=OPTIONS), SCHEMA, "upsert", ["id"])
    assert sink.one_row_per_key("upsert", ["id"]) and not sink.one_row_per_key("append", ["id"])
    client.query = lambda sql, parameters=None: (client.queries.append((sql, parameters))
                                                 or SimpleNamespace(result_rows=[(3,)]))
    eat = timezone(timedelta(hours=3))
    assert sink.count_synced(datetime(2026, 12, 28, 15, 0, 0, 123456, tzinfo=eat)) == 3
    sql, params = client.queries[-1]
    assert sql == ("SELECT count() FROM `db`.`orders` FINAL "
                   "WHERE `_sync_at` = toDateTime64(%(sync_at)s, 6, 'UTC')")
    assert params == {"sync_at": "2026-12-28 12:00:00.123456"}  # In UTC


def test_drop_table_reports_a_missing_table_and_drops_nothing_on_a_dry_run(client):
    assert load.ClickHouseSink(ConnParams()).drop_table(Endpoint("db", None, "orders"), dry_run=True) is False
    assert not any(c.startswith("DROP") for c in client.commands)
