"""include/connectors/postgres/: SELECT, INSERT/upsert SQL and DDL - plus the newer-only upsert run on SQLite."""

import re
import sqlite3
import sys
import types
from dataclasses import replace

import pytest

from include.connectors.base import (
    ConnectorError,
    ConnParams,
    Endpoint,
    ReadRequest,
    TableDriftError,
    check_version_column,
)
from include.connectors.postgres import client as pg_client
from include.connectors.postgres import extract, load
from include.models import SourceColumn, TableSchema, TargetColumn

COLS = [SourceColumn("id", "id"), SourceColumn("updatedAt", "updated_at")]


def _request(**kw):
    endpoint = kw.pop("endpoint", Endpoint(database="amtdb", schema="public", table="orders"))
    return ReadRequest(endpoint=endpoint, columns=COLS, **{"batch_size": 100, **kw})


def test_select_full_and_query():
    sql, params = extract.build_select(_request())
    assert sql == 'SELECT "id", "updatedAt" FROM "public"."orders"' and params == ()

    q = Endpoint(None, None, "x", query="SELECT * FROM t WHERE name LIKE 'a%'")
    sql, params = extract.build_select(_request(endpoint=q, incremental_key="updatedAt", last_value=5))
    assert "LIKE 'a%%'" in sql and sql.endswith('WHERE "updatedAt" >= %s ORDER BY "updatedAt"')
    assert params == (5,)


def test_identifiers_are_quoted():
    assert pg_client.quote_ident('we"ird') == '"we""ird"'


def test_insert_sql_per_mode():
    assert load.build_insert('"t"', ["id", "name"], "append", []) == 'INSERT INTO "t" ("id", "name") VALUES %s'
    assert load.build_insert('"amt"."t"', ["id", "name"], "upsert", ["id"]) == (
        'INSERT INTO "amt"."t" AS t ("id", "name") VALUES %s '
        'ON CONFLICT ("id") DO UPDATE SET "name" = EXCLUDED."name"'
    )
    assert load.build_insert('"t"', ["id"], "upsert", ["id"]).endswith('ON CONFLICT ("id") DO NOTHING')


def test_upsert_with_version_column_only_overwrites_when_not_older():
    sql = load.build_insert('"t"', ["id", "name", "updated_at"], "upsert", ["id"], "updated_at")
    assert sql.endswith(' WHERE (t."updated_at" IS NULL OR EXCLUDED."updated_at" IS NULL '
                        'OR EXCLUDED."updated_at" >= t."updated_at")')


def test_newer_only_upsert_end_to_end():
    """The generated Postgres upsert, executed: SQLite shares ON CONFLICT ... DO UPDATE ... WHERE"""
    columns = ["id", "name", "updated_at", "_sync_at"]
    sql = load.build_insert('"items"', columns, "upsert", ["id"], "updated_at").replace("VALUES %s",
                                                                                        "VALUES (?, ?, ?, ?)")
    db = sqlite3.connect(":memory:")
    db.execute('CREATE TABLE "items" ("id" INT PRIMARY KEY, "name" TEXT, "updated_at" TEXT, "_sync_at" TEXT)')
    db.executemany(sql, [(1, "a", "2026-01-02", "run1"), (2, "b", None, "run1"), (3, "c", "2026-01-02", "run1")])

    def stored(key):
        return db.execute('SELECT * FROM "items" WHERE id = ?', (key,)).fetchone()

    db.execute(sql, (1, "OLDER", "2026-01-01", "run2"))
    assert stored(1) == (1, "a", "2026-01-02", "run1")  # An older copy never replaces a newer one
    db.execute(sql, (1, "SAME", "2026-01-02", "run3"))
    assert stored(1) == (1, "SAME", "2026-01-02", "run3")  # Same version overwrites (re-reads, backfills)

    for row in [(2, "NULL-STORED", "2026-01-05", "run2"), (3, "NULL-INCOMING", None, "run2"),
                (4, "NEW", "2026-01-01", "run2")]:
        db.execute(sql, row)
    assert db.execute('SELECT * FROM "items" ORDER BY id').fetchall() == [
        (1, "SAME", "2026-01-02", "run3"),
        (2, "NULL-STORED", "2026-01-05", "run2"),  # Nothing stored to compare - overwritten
        (3, "NULL-INCOMING", None, "run2"),  # Nothing incoming to compare - overwritten
        (4, "NEW", "2026-01-01", "run2"),
    ]


def test_version_column_must_be_a_destination_column():
    endpoint = Endpoint(None, None, "t", version_column="updatedAt")
    assert check_version_column(endpoint, ["id", "updatedAt"], "append") is None  # Only upserts compare
    assert check_version_column(endpoint, ["id", "updatedAt"], "upsert") == "updatedAt"
    with pytest.raises(ConnectorError, match="'updatedAt' is not a destination column"):
        check_version_column(endpoint, ["id", "updated_at"], "upsert")


def test_create_table():
    schema = TableSchema([], [TargetColumn("id", "integer", nullable=False), TargetColumn("name", "varchar(50)")])
    assert load.build_create_table("amt", "t", schema, ["id"]) == (
        'CREATE TABLE IF NOT EXISTS "amt"."t" (\n    "id" integer NOT NULL,\n'
        '    "name" varchar(50),\n    PRIMARY KEY ("id")\n)'
    )


# ----------------------------------------------------------------------------
# client.py - the same functions as mysql/client.py
# ----------------------------------------------------------------------------

class OperationalError(Exception):
    """Stands in for psycopg2.OperationalError - libpq's message is all it carries"""


class FakeServer:
    """One Postgres server as the client functions see it: what exists, every statement run"""

    SPELLING = {"timestamptz": "timestamp with time zone", "varchar(50)": "character varying(50)"}

    def __init__(self):
        self.databases, self.schemas, self.tables = {"reporting"}, {"public"}, {"orders"}
        self.sql, self.closed, self.autocommit, self.dbname = [], False, False, None
        # Existing relations: columns as format_type prints them, and the primary key
        self.columns = {'"public"."orders"': [("id", "bigint")]}
        self.keys = {'"public"."orders"': ["id"]}
        self.synced = 0  # What count_synced's query finds

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        self.sql.append(sql)
        self._rows = []
        if sql.startswith('CREATE TABLE IF NOT EXISTS "pg_temp".'):  # The drift probe: Postgres spells the types
            relation, body = sql[len("CREATE TABLE IF NOT EXISTS "):].split(" (\n    ", 1)
            defs = [d.split(" ", 1) for d in body.removesuffix("\n)").split(",\n    ")]
            spelled = [(n.strip('"'), t.replace(" NOT NULL", "")) for n, t in defs]
            self.columns[relation] = [(n, self.SPELLING.get(t, t)) for n, t in spelled]
        elif "pg_index" in sql:
            self._rows = [(k,) for k in self.keys.get(params[0], [])]
        elif "pg_attribute" in sql:
            self._rows = list(self.columns.get(params[0], []))
        elif "information_schema.columns" in sql:
            self._rows = [(name,) for name, _ in self.columns.get(f'"{params[0]}"."{params[1]}"', [])]
        found = {"pg_database": self.databases, "information_schema.schemata": self.schemas,
                 "information_schema.tables": self.tables}
        self._row = next(((1,) for table, names in found.items() if table in sql and params[-1] in names), None)
        if sql.startswith("SELECT count(*)"):
            self._row = (self.synced,)

    def fetchone(self):
        return self._row

    def fetchall(self):
        return self._rows

    def commit(self):
        pass

    def close(self):
        self.closed = True


@pytest.fixture
def server(monkeypatch):
    fake = FakeServer()

    def connect(conn, database=None, schema=None):
        fake.dbname = database or conn.database
        return fake

    monkeypatch.setattr(pg_client, "connect", connect)
    monkeypatch.setitem(sys.modules, "psycopg2", types.SimpleNamespace(OperationalError=OperationalError))
    return fake


# A complete connection, as the registry gives it - the client takes every value from it, defaults nothing
CONN = ConnParams(host="db", port=5432, login="etl", password="pw", database="reporting", conn_id="pg_db",
                  extra={"connect_timeout": 30, "statement_timeout": 300000, "sslmode": "require"})


def test_conn_config():
    assert pg_client.get_conn_config(CONN) == {
        "host": "db", "port": 5432, "user": "etl", "password": "pw", "dbname": "reporting",
        "sslmode": "require", "connect_timeout": 30, "application_name": "dataflow",
        "options": "-c statement_timeout=300000",  # No schema: the server's own search_path
    }


def test_search_path_is_the_endpoints_schema():
    assert pg_client.get_conn_config(CONN, schema="fma")["options"] == \
        "-c statement_timeout=300000 -c search_path=fma"


def test_application_name_is_the_session_label_cut_to_postgres_limit():
    assert pg_client.get_conn_config(replace(CONN, session_label="airflow:etl_x__daily.orders"))[
        "application_name"] == "airflow:etl_x__daily.orders"
    long = "airflow:etl_" + "x" * 60 + "__daily.customers"
    name = pg_client.get_conn_config(replace(CONN, session_label=long))["application_name"]
    assert len(name.encode()) == 63 and name.startswith("~") and name.endswith("__daily.customers")


def test_conn_config_database_override():
    assert pg_client.get_conn_config(CONN, "postgres")["dbname"] == "postgres"


@pytest.mark.parametrize("missing", ["host", "database", "connect_timeout", "statement_timeout", "sslmode"])
def test_conn_config_has_no_defaults(missing):
    conn = replace(CONN, **{missing: None}) if missing in ("host", "database") else \
        replace(CONN, extra={k: v for k, v in CONN.extra.items() if k != missing})
    with pytest.raises(ConnectorError, match=f"connection pg_db has no {missing} - set it in "
                                             "include/configs/_shared/connections.yml"):
        pg_client.get_conn_config(conn)


def test_validate_conn_connects_and_selects(server):
    pg_client.validate_conn(ConnParams(host="db", database="reporting"))
    assert server.sql == ["SELECT 1"] and server.closed  # No schema check: connections have no schema


@pytest.mark.parametrize("libpq, message", [
    ('connection to server at "db" failed: FATAL:  password authentication failed for user "etl"',
     "login 'etl' refused on db:5432"),
    ('connection to server at "db" failed: FATAL:  database "reporting" does not exist',
     "database 'reporting' doesn't exist on db:5432"),
    ('could not translate host name "db" to address: Name or service not known',
     "can't reach db:5432 - check host and port"),
    ("server closed the connection unexpectedly", "db:5432: server closed the connection unexpectedly"),
])
def test_validate_conn_names_the_cause(server, monkeypatch, libpq, message):
    def refuse(conn, database=None, schema=None):
        raise OperationalError(libpq)

    monkeypatch.setattr(pg_client, "connect", refuse)
    with pytest.raises(ConnectorError, match=re.escape(message)):
        pg_client.validate_conn(CONN)


@pytest.mark.parametrize("name, created", [("reporting", False), ("quotes_test", True)])
def test_create_database_from_the_maintenance_db(server, name, created):
    assert pg_client.create_database(ConnParams(host="db", extra={"create_database": True}), name) is created
    assert server.dbname == "postgres" and server.autocommit  # CREATE DATABASE can't run in a transaction
    assert (f'CREATE DATABASE "{name}"' in server.sql) is created and server.closed


def test_missing_database_without_the_flag_fails(server):
    with pytest.raises(ConnectorError, match="database 'reportnig' doesn't exist on db - .*create_database: true"):
        pg_client.create_database(ConnParams(host="db"), "reportnig")
    assert not any(s.startswith("CREATE DATABASE") for s in server.sql)


@pytest.mark.parametrize("name, created", [("public", False), ("quotes", True)])
def test_create_schema_only_if_missing(server, name, created):
    assert pg_client.create_schema(server, name) is created
    assert (f'CREATE SCHEMA IF NOT EXISTS "{name}"' in server.sql) is created


@pytest.mark.parametrize("table, created", [("orders", False), ("quotes", True)])
def test_create_table_only_if_missing(server, monkeypatch, table, created):
    monkeypatch.setattr(load, "connect", lambda conn, database=None, schema=None: server)
    schema = TableSchema([], [TargetColumn("id", "bigint", nullable=False)])
    sink = load.PostgresSink(ConnParams())
    sink.prepare(Endpoint("reporting", "public", table), schema, "append", ["id"])  # Binds the sink, then creates
    assert sink.table_exists() is (not created)
    assert any(s.startswith(f'CREATE TABLE IF NOT EXISTS "public"."{table}"') for s in server.sql) is created


@pytest.mark.parametrize("flag", [False, True])
def test_sink_creates_the_database_only_on_connections_that_allow_it(server, monkeypatch, flag):
    created = []
    monkeypatch.setattr(load, "create_database", lambda conn, name: created.append(name))
    monkeypatch.setattr(load, "connect", lambda conn, database=None, schema=None: server)
    sink = load.PostgresSink(ConnParams(database="other", extra={"create_database": flag}))
    schema = TableSchema([], [TargetColumn("id", "bigint", nullable=False)])
    sink.prepare(Endpoint("quotes_test", "quotes", "t"), schema, "append", [])
    assert created == (["quotes_test"] if flag else [])  # The pipeline's database, never the connection's
    assert 'CREATE SCHEMA IF NOT EXISTS "quotes"' in server.sql  # Schemas: always created when missing
    assert any(s.startswith('CREATE TABLE IF NOT EXISTS "quotes"."t"') for s in server.sql)


def test_sink_and_source_need_the_pipelines_database(server):
    sink = load.PostgresSink(ConnParams(database="other"))
    with pytest.raises(ConnectorError, match="Postgres destination 't' names no database - set destination.database"):
        sink.prepare(Endpoint(None, "quotes", "t"), TableSchema([], []), "append", [])
    source = extract.PostgresSource(ConnParams(database="other"))
    with pytest.raises(ConnectorError, match="Postgres source 't' names no database - set source.database"):
        list(source.read(ReadRequest(Endpoint(None, "public", "t"), COLS, 100)))


def test_an_existing_table_that_matches_passes_whatever_the_spelling(server, monkeypatch):
    """varchar(50) / timestamptz in the contract, character varying(50) / timestamp with time zone in the table"""
    monkeypatch.setattr(load, "connect", lambda conn, database=None, schema=None: server)
    server.columns['"public"."orders"'] = [("id", "bigint"), ("name", "character varying(50)"),
                                           ("_sync_at", "timestamp with time zone")]
    schema = TableSchema([], [TargetColumn("id", "bigint", nullable=False), TargetColumn("name", "varchar(50)"),
                              TargetColumn("_sync_at", "timestamptz")])
    load.PostgresSink(ConnParams()).prepare(Endpoint("reporting", "public", "orders"), schema, "upsert", ["id"])
    assert 'DROP TABLE IF EXISTS "pg_temp"."orders__dataflow_drift"' in server.sql  # The probe is cleaned up


@pytest.mark.parametrize("columns, key, contract, problem", [
    ([("id", "bigint"), ("name", "text")], ["id"], [("id", "bigint"), ("name", "integer")],
     "column 'name' is text in the table, integer in the contract"),
    ([("id", "bigint"), ("old_name", "text")], ["id"], [("id", "bigint")],
     r"columns the contract doesn't \(renamed or removed\): \['old_name'\]"),
    ([("id", "bigint"), ("name", "text")], ["name"], [("id", "bigint"), ("name", "text")],
     r"primary key is \['name'\] in the table, \['id'\] in the config"),
])
def test_a_drifted_table_fails_before_anything_changes(server, monkeypatch, columns, key, contract, problem):
    monkeypatch.setattr(load, "connect", lambda conn, database=None, schema=None: server)
    server.columns['"public"."orders"'], server.keys['"public"."orders"'] = columns, key
    schema = TableSchema([], [TargetColumn(n, t, nullable=n != "id") for n, t in contract])
    with pytest.raises(TableDriftError, match=problem):
        load.PostgresSink(ConnParams()).prepare(Endpoint("reporting", "public", "orders"), schema, "upsert", ["id"])
    assert not any(s.startswith("ALTER TABLE") for s in server.sql)  # Never retyped, dropped or added to


def test_a_new_contract_column_is_added_to_an_existing_table(server, monkeypatch):
    monkeypatch.setattr(load, "connect", lambda conn, database=None, schema=None: server)
    schema = TableSchema([], [TargetColumn("id", "bigint", nullable=False), TargetColumn("email", "text")])
    load.PostgresSink(ConnParams()).prepare(Endpoint("reporting", "public", "orders"), schema, "upsert", ["id"])
    assert 'ALTER TABLE "public"."orders" ADD COLUMN IF NOT EXISTS "email" text' in server.sql


def test_keyed_tables_have_one_row_per_key_and_count_the_runs_rows(server, monkeypatch):
    monkeypatch.setattr(load, "connect", lambda conn, database=None, schema=None: server)
    schema = TableSchema([], [TargetColumn("id", "bigint", nullable=False),
                              TargetColumn("_sync_at", "timestamptz", auto_generated=True)])
    server.columns['"public"."orders"'].append(("_sync_at", "timestamp with time zone"))
    sink = load.PostgresSink(ConnParams())
    sink.prepare(Endpoint("reporting", "public", "orders"), schema, "upsert", ["id"])
    assert sink.one_row_per_key("append", ["id"]) and not sink.one_row_per_key("upsert", [])
    server.synced = 258
    assert sink.count_synced("the run's value") == 258
    assert server.sql[-1] == 'SELECT count(*) FROM "public"."orders" WHERE "_sync_at" = %s'


@pytest.mark.parametrize("dry_run", [True, False])
def test_drop_table_drops_only_when_not_a_dry_run(server, monkeypatch, dry_run):
    monkeypatch.setattr(load, "connect", lambda conn, database=None, schema=None: server)
    assert load.PostgresSink(ConnParams()).drop_table(Endpoint("reporting", "public", "orders"), dry_run) is True
    drops = [s for s in server.sql if s.startswith("DROP")]
    assert drops == ([] if dry_run else ['DROP TABLE IF EXISTS "public"."orders"',
                                         'DROP TABLE IF EXISTS "public"."orders__dataflow_stage"'])


def test_sinks_without_a_table_refuse_to_drop():
    from include.connectors.kafka.load import KafkaSink

    with pytest.raises(ConnectorError, match="KafkaSink has no table to drop"):
        KafkaSink(ConnParams()).drop_table(Endpoint(None, None, "topic"), dry_run=True)


def test_json_columns_are_sent_as_json(monkeypatch):
    """psycopg2 can't adapt a dict - lists and dicts bound for json/jsonb go as psycopg2's Json"""
    extras = pytest.importorskip("psycopg2.extras")
    sent = []
    monkeypatch.setattr(extras, "execute_values", lambda cur, sql, values, page_size: sent.extend(values))

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    sink = load.PostgresSink(ConnParams())
    sink._db = types.SimpleNamespace(cursor=Cursor, commit=lambda: None)
    sink._columns, sink._json_columns = ["id", "topics", "note"], {"topics"}
    sink.write([{"id": "1", "topics": [{"id": "8"}], "note": "x"}, {"id": "2", "topics": None, "note": None}])

    (_, topics, note), second = sent
    assert isinstance(topics, extras.Json) and topics.adapted == [{"id": "8"}] and note == "x"
    assert second == ("2", None, None)
