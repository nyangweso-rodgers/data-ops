"""include/connectors/mysql/: SELECT/flag handling, sink SQL and the replace (RENAME swap) flow on a fake MySQLdb."""

import re
import sys
import types
from dataclasses import replace

import pytest

from include.connectors.base import ConnectorError, ConnParams, Endpoint, ReadRequest, TableDriftError
from include.connectors.mysql import client as mysql_client
from include.connectors.mysql import extract, load
from include.models import SourceColumn, TableSchema, TargetColumn

SCHEMA = TableSchema([], [TargetColumn("id", "bigint", nullable=False), TargetColumn("name", "varchar(50)")])
COLS = [SourceColumn("id", "id"), SourceColumn("updatedAt", "updated_at")]


def test_select_incremental_and_query():
    request = ReadRequest(Endpoint("amtdb", None, "orders"), COLS, 100, incremental_key="updatedAt", last_value=1,
                          inclusive=False)
    sql, params = extract.build_select(request)
    assert sql == "SELECT `id`, `updatedAt` FROM `amtdb`.`orders` WHERE `updatedAt` > %s ORDER BY `updatedAt`"
    assert params == (1,)

    q = Endpoint("amtdb", None, "x", query="SELECT * FROM t WHERE s LIKE 'a%'")
    sql, params = extract.build_select(ReadRequest(q, COLS, 100))
    assert sql == "SELECT `id`, `updatedAt` FROM (SELECT * FROM t WHERE s LIKE 'a%%') AS q" and params == ()


@pytest.mark.parametrize("value, expected", [(0, False), (1, True), (b"\x00", False), (b"\x01", True), (None, None)])
def test_tinyint1_and_bit1_become_booleans(value, expected):
    assert extract.as_flag(value) is expected


def test_identifiers_are_quoted():
    assert mysql_client.quote_ident("we`ird") == "`we``ird`"


def test_upsert_with_version_column_assigns_it_last():
    sql = load.build_insert("`t`", ["id", "updated_at", "name"], "upsert", ["id"], "updated_at")
    newer = "(`updated_at` IS NULL OR VALUES(`updated_at`) IS NULL OR VALUES(`updated_at`) >= `updated_at`)"
    assert sql.endswith(
        f"ON DUPLICATE KEY UPDATE `name` = IF({newer}, VALUES(`name`), `name`), "
        f"`updated_at` = IF({newer}, VALUES(`updated_at`), `updated_at`)"
    )  # Every column is decided against the stored version, before the version itself changes


class FakeCursor:
    def __init__(self, db):
        self.db, self._rows = db, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.db.sql.append(sql)
        if "information_schema.SCHEMATA" in sql:
            self._rows = [] if self.db.missing else [(1,)]
        elif "information_schema.TABLES" in sql:
            self._rows = [(1,)] if self.db.table_exists else []
        elif "COLUMN_TYPE" in sql:
            self._rows = list(self.db.columns.items())
        elif "information_schema.COLUMNS" in sql:
            self._rows = [(name,) for name in self.db.columns]
        elif "KEY_COLUMN_USAGE" in sql:
            self._rows = [(k,) for k in self.db.key]
        elif sql.startswith("SELECT COUNT(*)"):
            self._rows = [(self.db.synced,)]
        else:
            self._rows = []

    def executemany(self, sql, values):
        self.db.many.append((sql, values))

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class FakeDB:
    def __init__(self):
        self.sql, self.many, self.commits, self.rollbacks, self.closed = [], [], 0, 0, False
        self.missing = False  # The database create_database looks for doesn't exist
        self.table_exists = False
        self.columns, self.key = {"id": "bigint"}, ["id"]  # The existing table, as information_schema shows it
        self.synced = 0  # What count_synced's query finds

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


@pytest.fixture
def db(monkeypatch):
    fake = FakeDB()
    monkeypatch.setattr(load, "connect", lambda conn, database=None, streaming=False: fake)
    return fake


def test_insert_and_create_sql():
    assert load.build_insert("`d`.`t`", ["id", "name"], "upsert", ["id"]) == (
        "INSERT INTO `d`.`t` (`id`, `name`) VALUES (%s, %s) ON DUPLICATE KEY UPDATE `name` = VALUES(`name`)"
    )
    assert load.build_insert("`t`", ["id"], "upsert", ["id"]).endswith("ON DUPLICATE KEY UPDATE `id` = VALUES(`id`)")
    assert load.build_insert("`t`", ["id"], "append", []) == "INSERT INTO `t` (`id`) VALUES (%s)"
    assert load.build_create_table("d", "t", SCHEMA, ["id"]) == (
        "CREATE TABLE IF NOT EXISTS `d`.`t` (\n    `id` bigint NOT NULL,\n    `name` varchar(50),\n"
        "    PRIMARY KEY (`id`)\n)"
    )


def test_replace_swaps_with_rename(db):
    with load.MySQLSink(ConnParams()) as sink:
        sink.prepare(Endpoint("rep", None, "t"), SCHEMA, "replace", ["id"])
        sink.write([{"id": 1, "name": "a"}])
        sink.finalize(True)

    assert "ALTER TABLE `rep`.`t` ADD COLUMN `name` varchar(50)" in db.sql  # Only the missing column
    assert "CREATE TABLE `rep`.`t__dataflow_stage` LIKE `rep`.`t`" in db.sql
    assert db.many == [("INSERT INTO `rep`.`t__dataflow_stage` (`id`, `name`) VALUES (%s, %s)", [(1, "a")])]
    assert db.sql[-2:] == ["RENAME TABLE `rep`.`t` TO `rep`.`t__dataflow_old`, `rep`.`t__dataflow_stage` TO `rep`.`t`",
                           "DROP TABLE `rep`.`t__dataflow_old`"]
    assert db.closed


def test_lists_and_dicts_written_as_json(db):
    schema = TableSchema([], [TargetColumn("id", "varchar(255)", nullable=False), TargetColumn("tags", "json")])
    with load.MySQLSink(ConnParams()) as sink:
        sink.prepare(Endpoint("rep", None, "t"), schema, "append", [])
        sink.write([{"id": "a", "tags": ["x", "y"]}, {"id": "b", "tags": {"k": 1}}, {"id": "c", "tags": None}])
    assert db.many[0][1] == [("a", '["x", "y"]'), ("b", '{"k": 1}'), ("c", None)]


@pytest.mark.parametrize("exists", [False, True])
def test_create_table_only_if_missing(db, exists):
    db.table_exists = exists
    sink = load.MySQLSink(ConnParams())
    sink.prepare(Endpoint("rep", None, "t"), SCHEMA, "append", ["id"])  # Binds the sink, then creates
    assert sink.table_exists() is exists
    assert any(s.startswith("CREATE TABLE IF NOT EXISTS `rep`.`t`") for s in db.sql) is (not exists)


def test_failed_append_rolls_back(db):
    sink = load.MySQLSink(ConnParams())
    sink.prepare(Endpoint("rep", None, "t"), SCHEMA, "append", [])
    sink.finalize(False)
    assert db.rollbacks == 1 and not any(s.startswith("RENAME") for s in db.sql)


# ----------------------------------------------------------------------------
# client.py - the same functions as postgres/client.py
# ----------------------------------------------------------------------------

class OperationalError(Exception):
    """Stands in for MySQLdb.OperationalError: args = (code, message)"""


@pytest.fixture
def server(monkeypatch):
    """client.connect → a FakeDB; MySQLdb → just its OperationalError (validate_conn catches it)"""
    fake = FakeDB()
    monkeypatch.setattr(mysql_client, "connect", lambda conn, database=None, streaming=False: fake)
    monkeypatch.setitem(sys.modules, "MySQLdb", types.SimpleNamespace(OperationalError=OperationalError))
    return fake


# A complete connection, as the registry gives it - the client takes every value from it, defaults nothing
CONN = ConnParams(host="db", port=3306, login="etl", password="pw", database="test", conn_id="my_db",
                  extra={"connect_timeout": 30, "read_timeout": 300, "charset": "utf8mb4"})


def test_conn_config():
    conn = replace(CONN, extra={**CONN.extra, "write_timeout": "60"})
    assert mysql_client.get_conn_config(conn) == {
        "host": "db", "port": 3306, "user": "etl", "passwd": "pw", "db": "test", "charset": "utf8mb4",
        "connect_timeout": 30, "read_timeout": 300, "write_timeout": 60,
    }
    assert mysql_client.get_conn_config(conn, "other")["db"] == "other"
    assert mysql_client.get_conn_config(conn, "")["db"] == ""  # No database - for create_database
    assert "write_timeout" not in mysql_client.get_conn_config(CONN)  # Optional - left out, not defaulted


@pytest.mark.parametrize("missing", ["port", "database", "connect_timeout", "read_timeout", "charset"])
def test_conn_config_has_no_defaults(missing):
    conn = replace(CONN, **{missing: None}) if missing in ("port", "database") else \
        replace(CONN, extra={k: v for k, v in CONN.extra.items() if k != missing})
    with pytest.raises(ConnectorError, match=f"connection my_db has no {missing} - set it in "
                                             "include/configs/_shared/connections.yml"):
        mysql_client.get_conn_config(conn)


def test_validate_conn_runs_a_query_and_closes(server):
    mysql_client.validate_conn(ConnParams(host="db"))
    assert server.sql == ["SELECT 1"] and server.closed


@pytest.mark.parametrize("code, message", [
    (2003, "can't reach db:3306 - check host and port"),
    (1045, "login 'etl' refused on db:3306"),
    (1049, "database 'test' doesn't exist on db:3306"),
    (1203, "db:3306: (1203, 'server says no')"),  # Anything else - as MySQL says it
])
def test_validate_conn_names_the_cause(server, monkeypatch, code, message):
    def refuse(conn, database=None, streaming=False):
        raise OperationalError(code, "server says no")

    monkeypatch.setattr(mysql_client, "connect", refuse)
    with pytest.raises(ConnectorError, match=re.escape(message)):
        mysql_client.validate_conn(CONN)


@pytest.mark.parametrize("missing, created", [(False, False), (True, True)])
def test_create_database_only_if_missing(server, missing, created):
    server.missing = missing
    conn = ConnParams(host="db", extra={"create_database": True})
    assert mysql_client.create_database(conn, "test") is created
    assert ("CREATE DATABASE IF NOT EXISTS `test`" in server.sql) is created and server.closed


def test_missing_database_without_the_flag_fails(server):
    server.missing = True
    with pytest.raises(ConnectorError, match="database 'tset' doesn't exist on db - .*create_database: true"):
        mysql_client.create_database(ConnParams(host="db"), "tset")
    assert not any(s.startswith("CREATE DATABASE") for s in server.sql)


@pytest.mark.parametrize("flag", [False, True])
def test_sink_creates_the_database_only_on_connections_that_allow_it(db, monkeypatch, flag):
    created = []
    monkeypatch.setattr(load, "create_database", lambda conn, name: created.append(name))
    with load.MySQLSink(ConnParams(database="other", extra={"create_database": flag})) as sink:
        sink.prepare(Endpoint("test", None, "t"), SCHEMA, "append", [])
    assert created == (["test"] if flag else [])  # The pipeline's database, never the connection's


def test_sink_and_source_need_the_pipelines_database(db):
    sink = load.MySQLSink(ConnParams(database="other"))
    with pytest.raises(ConnectorError, match="MySQL destination 't' names no database - set destination.database"):
        sink.prepare(Endpoint(None, None, "t"), SCHEMA, "append", [])
    source = extract.MySQLSource(ConnParams(database="other"))
    with pytest.raises(ConnectorError, match="MySQL source 't' names no database - set source.database"):
        list(source.read(ReadRequest(Endpoint(None, None, "t"), COLS, 100)))


def test_an_existing_table_that_matches_passes_whatever_the_spelling(db):
    """int(11) / tinyint(1) as older MySQL shows them, integer / boolean as a contract may write them"""
    db.table_exists, db.columns = True, {"id": "int(11)", "active": "tinyint(1)", "name": "VARCHAR(50)"}
    schema = TableSchema([], [TargetColumn("id", "integer", nullable=False), TargetColumn("active", "boolean"),
                              TargetColumn("name", "varchar(50)")])
    load.MySQLSink(ConnParams()).prepare(Endpoint("rep", None, "t"), schema, "upsert", ["id"])


@pytest.mark.parametrize("columns, key, problem", [
    ({"id": "bigint", "name": "text"}, ["id"], "column 'name' is text in the table, varchar[(]50[)] in the contract"),
    ({"id": "bigint", "name": "varchar(50)", "old": "text"}, ["id"], r"renamed or removed\): \['old'\]"),
    ({"id": "bigint", "name": "varchar(50)"}, [], r"primary key is \[\] in the table, \['id'\] in the config"),
])
def test_a_drifted_table_fails_before_anything_changes(db, columns, key, problem):
    db.table_exists, db.columns, db.key = True, columns, key
    with pytest.raises(TableDriftError, match=problem):
        load.MySQLSink(ConnParams()).prepare(Endpoint("rep", None, "t"), SCHEMA, "upsert", ["id"])
    assert not any(s.startswith("ALTER TABLE") for s in db.sql)


@pytest.mark.parametrize("spelled, expected", [
    ("INT(11)", "int"), ("integer", "int"), ("bigint(20) unsigned", "bigint unsigned"), ("tinyint(1)", "tinyint(1)"),
    ("boolean", "tinyint(1)"), ("decimal", "decimal(10,0)"), ("DECIMAL(10, 2)", "decimal(10,2)"), ("json", "json"),
])
def test_mysql_type_spelling(spelled, expected):
    assert load.mysql_type(spelled) == expected


def test_keyed_tables_have_one_row_per_key_and_count_the_runs_rows(db):
    schema = TableSchema([], [TargetColumn("id", "bigint", nullable=False),
                              TargetColumn("_sync_at", "datetime(6)", auto_generated=True)])
    sink = load.MySQLSink(ConnParams())
    sink.prepare(Endpoint("rep", None, "t"), schema, "upsert", ["id"])
    assert sink.one_row_per_key("replace", ["id"]) and not sink.one_row_per_key("append", [])
    db.synced = 12
    assert sink.count_synced("the run's value") == 12
    assert db.sql[-1] == "SELECT COUNT(*) FROM `rep`.`t` WHERE `_sync_at` = %s"


def test_drop_table_drops_the_table_and_its_leftovers(db):
    db.table_exists = True
    assert load.MySQLSink(ConnParams()).drop_table(Endpoint("rep", None, "t"), dry_run=False) is True
    assert [s for s in db.sql if s.startswith("DROP")] == [
        "DROP TABLE IF EXISTS `rep`.`t`", "DROP TABLE IF EXISTS `rep`.`t__dataflow_stage`",
        "DROP TABLE IF EXISTS `rep`.`t__dataflow_old`"]
