"""include/loaders/schema.py: source contracts load, map onto sinks, and anything that isn't a contract is rejected."""

import pytest

from include.loaders.config import SCHEMAS_ROOT, load_table_specs
from include.loaders.schema import SYNC_AT_COLUMN, load_contract, load_schema, snake_case
from include.mappers import type_mapper as mapper
from include.models import SchemaError

CONTRACTS = sorted(p.relative_to(SCHEMAS_ROOT).as_posix() for p in SCHEMAS_ROOT.rglob("*.yml"))


# ----------------------------------------------------------------------------
# The repo's contracts
# ----------------------------------------------------------------------------

@pytest.mark.parametrize("spec", load_table_specs(), ids=lambda s: s.state_key)
def test_config_schemas_load(spec):
    schema = load_schema(SCHEMAS_ROOT / spec.schema_path, spec.sink.connector, spec.column_naming,
                         primary_key=spec.primary_key)
    assert schema.source_columns
    if spec.incremental_key:
        schema.source_column(spec.incremental_key)
    if spec.write_mode == "upsert":
        assert schema.target_primary_key, f"{spec.state_key}: upsert needs a primary_key"


@pytest.mark.parametrize("contract", CONTRACTS)
def test_every_contract_maps_onto_every_sink_with_tables(contract):
    """Reusability: a contract lands in every sink its source type has tables for"""
    dialect = load_contract(SCHEMAS_ROOT / contract).dialect
    sinks = [sink for source, sink in mapper.TYPE_MAPS if source == dialect]
    assert sinks
    for sink in sinks:
        schema = load_schema(SCHEMAS_ROOT / contract, sink, "snake_case", primary_key=None)
        assert schema.target_columns[-1].name == SYNC_AT_COLUMN and schema.target_columns[-1].auto_generated
        assert len(schema.target_columns) == len(schema.source_columns) + 1


def test_mysql_contract_to_postgres_with_snake_case():
    schema = load_schema(SCHEMAS_ROOT / "mysql/amt/products.yml", "postgres", "snake_case", primary_key=["id"])
    assert schema.source_column("updatedAt").target == "updated_at"
    assert schema.primary_key == ("id",) and schema.target_primary_key == ["id"]
    targets = {c.name: c for c in schema.target_columns}
    assert (targets["id"].type, targets["id"].nullable, targets["id"].primary_key) == ("integer", False, True)
    assert targets["is_refurb"].type == "smallint"
    assert targets[SYNC_AT_COLUMN].type == "timestamptz"


def test_same_contract_different_sinks():
    premises = SCHEMAS_ROOT / "postgres/sunculture_ep/public/premises.yml"
    by_sink = {sink: {c.name: c.type for c in load_schema(premises, sink, primary_key=["id"]).target_columns}
               for sink in ("postgres", "clickhouse", "bigquery")}
    assert by_sink["postgres"]["account_id"] == "integer[]"
    assert by_sink["clickhouse"]["account_id"] == "Array(Int32)"
    assert by_sink["bigquery"]["account_id"] == "ARRAY<INT64>"
    assert by_sink["clickhouse"]["premise_name"] == "Nullable(String)"  # Nullable in the contract
    assert by_sink["clickhouse"]["id"] == "UUID"  # Primary key: never Nullable


def test_api_contracts_keep_source_paths_and_endpoint():
    issues = load_schema(SCHEMAS_ROOT / "apis/jira/issues.yml", "postgres", primary_key=None)
    assert issues.source_column("updated_at").source_path == "fields.updated"
    assert {c.name: c.type for c in issues.target_columns}["updated_at"] == "timestamptz"
    assert issues.endpoint == "/rest/api/3/search/jql"

    sprints = load_contract(SCHEMAS_ROOT / "apis/jira/sprints.yml")
    assert (sprints.dialect, sprints.primary_key) == ("jira_api", ("id",))
    assert load_schema(SCHEMAS_ROOT / "apis/jira/sprints.yml", "postgres", "snake_case", primary_key=None) \
        .source_column("startDate").target == "start_date"


# ----------------------------------------------------------------------------
# Contract rules
# ----------------------------------------------------------------------------

def test_primary_key_columns_become_not_null(write_contract):
    path = write_contract({"id": {"type": "int", "nullable": True}, "name": {"type": "varchar(10)"}},
                          primary_key=["id"])
    contract = load_contract(path)
    assert contract.primary_key == ("id",)
    assert {c.name: c.nullable for c in contract.columns} == {"id": False, "name": True}


@pytest.mark.parametrize("columns, kwargs, message", [
    ({"a": {"type": "int"}}, {"primary_key": "a"}, "primary_key must be a list"),
    ({"a": {"type": "int"}}, {"primary_key": ["a", "a"]}, "primary_key must be a list of distinct"),
    ({"a": {"type": "int"}}, {"primary_key": ["b"]}, r"primary_key \['b'\] must be active"),
    ({"a": {"type": "int"}, "b": {"type": "int", "active": False}}, {"primary_key": ["b"]}, "must be active"),
    ({"a": {"type": "int", "primary_key": True}}, {}, "primary_key moved to the table"),
    ({"a": {"type": "int", "target": "b"}}, {}, "'target' is not part of"),
    ({"a": {"type": "int", "nulable": True}}, {}, r"unknown keys \['nulable'\]"),
    ({"a": {"nullable": True}}, {}, "type is required"),
    ({"a": {"type": "int", "nullable": "false"}}, {}, "nullable must be true or false"),
    ({"a": {"type": "int", "active": False}}, {}, "no active source columns"),
    ({"a": {"type": "int"}}, {"type": "oracle"}, "source.type 'oracle' has no type tables"),
    ({"a": {"type": "string"}}, {"type": "jira_api"}, "source.endpoint is required for jira_api"),
    ({"a": {"type": "string"}}, {"type": "jira_api", "endpoint": "rest/x"}, "starting with '/'"),
    ({"a": {"type": "int"}}, {"endpoint": "/x"}, "source.endpoint is only for API contracts"),
])
def test_malformed_contract_rejected(write_contract, columns, kwargs, message):
    with pytest.raises(SchemaError, match=message):
        load_contract(write_contract(columns, **kwargs))


def test_every_bad_column_reported_at_once(write_contract):
    path = write_contract({"a": {"nullable": True}, "b": {"type": "int", "active": "yes"}, "c": {"type": "int"}})
    with pytest.raises(SchemaError, match=r"2 invalid column\(s\)") as e:
        load_contract(path)
    assert "source.columns.a" in str(e.value) and "source.columns.b" in str(e.value)


@pytest.mark.parametrize("meta, message", [
    ({"version": "1.0", "created": "2026-01-01", "owner": "x"}, r"missing required keys \['description'\]"),
    ({"version": 1.0, "created": "2026-01-01", "owner": "x", "description": "d"}, "version must be a quoted"),
    ({"version": "1.0", "created": "yesterday", "owner": "x", "description": "d"}, "created must be a YYYY-MM-DD"),
    ({"version": "1.0", "created": "2026-01-01", "owner": " ", "description": "d"}, "owner must be a non-empty"),
    ("v1", "_meta must be a mapping"),
])
def test_meta_required_and_checked(write_contract, meta, message):
    with pytest.raises(SchemaError, match=message):
        load_contract(write_contract({"a": {"type": "int"}}, meta=meta))


def test_targets_section_and_missing_meta_rejected(write_raw):
    with pytest.raises(SchemaError, match="'targets' is not part of"):
        load_contract(write_raw("source: {type: mysql, columns: {a: {type: int}}}\ntargets: {}\n"))
    with pytest.raises(SchemaError, match=r"missing required keys \['_meta'\]"):
        load_contract(write_raw("source: {type: mysql, columns: {a: {type: int}}}\n"))


# ----------------------------------------------------------------------------
# Mapping onto a sink
# ----------------------------------------------------------------------------

def test_unmappable_type_names_the_column(write_contract):
    path = write_contract({"span": {"type": "interval"}}, type="postgres", database="db", schema="s", table="t")
    missing = "column 'span' → postgres: type 'interval' is missing from POSTGRES_TO_POSTGRES - add 'interval' to it"
    with pytest.raises(SchemaError, match=missing):
        load_schema(path, "postgres", primary_key=None)


def test_missing_contract_and_unknown_sink():
    with pytest.raises(SchemaError, match="not found"):
        load_contract(SCHEMAS_ROOT / "mysql/amt/nope.yml")
    with pytest.raises(SchemaError, match="no type mapping from mysql to oracle"):
        load_schema(SCHEMAS_ROOT / "mysql/amt/products.yml", "oracle", primary_key=None)


def test_destination_name_clashes_rejected(write_contract):
    with pytest.raises(SchemaError, match="both map to 'user_id'"):
        load_schema(write_contract({"userId": {"type": "int"}, "user_id": {"type": "int"}}), "postgres", "snake_case",
                    primary_key=None)
    with pytest.raises(SchemaError, match="_sync_at"):
        load_schema(write_contract({SYNC_AT_COLUMN: {"type": "datetime"}}), "postgres", primary_key=None)
    with pytest.raises(SchemaError, match="destination name would be empty"):
        load_schema(write_contract({"__": {"type": "int"}}), "postgres", "snake_case", primary_key=None)


def test_column_naming_source_keeps_names(write_contract):
    schema = load_schema(write_contract({"userId": {"type": "int"}}), "postgres", "source", primary_key=None)
    assert schema.source_column("userId").target == "userId"
    with pytest.raises(SchemaError, match="column_naming must be one of"):
        load_schema(write_contract({"a": {"type": "int"}}), "postgres", "camel", primary_key=None)


def test_destination_key_is_the_configs_not_the_contracts(write_contract):
    """The pipeline config's primary_key keys the destination; the contract's key stays NOT NULL"""
    path = write_contract({"id": {"type": "integer"}, "code": {"type": "string"}, "name": {"type": "string"}},
                          type="quotes_api", endpoint="/random", primary_key=["id"])
    schema = load_schema(path, "mysql", primary_key=["code"])
    assert schema.primary_key == ("code",) and schema.target_primary_key == ["code"]
    targets = {c.name: c for c in schema.target_columns}
    code = targets["code"]
    assert (code.type, code.nullable, code.primary_key) == ("varchar(255)", False, True)  # MySQL can't key TEXT
    assert (targets["id"].nullable, targets["id"].primary_key) == (False, False)  # The source's key: never null
    assert targets["name"].nullable
    assert load_schema(path, "mysql", primary_key=None).target_primary_key == []


@pytest.mark.parametrize("key, message", [
    (["nope"], r"primary_key \['nope'\] must be active columns"),
    (["id", "id"], "primary_key must be a list of distinct"),
])
def test_destination_key_must_be_active_contract_columns(write_contract, key, message):
    path = write_contract({"id": {"type": "int"}, "old": {"type": "int", "active": False}})
    with pytest.raises(SchemaError, match=message):
        load_schema(path, "postgres", primary_key=key)
    with pytest.raises(SchemaError, match="must be active columns"):
        load_schema(path, "postgres", primary_key=["old"])


@pytest.mark.parametrize("name, expected", [
    ("updatedAt", "updated_at"), ("parentAccountID", "parent_account_id"), ("already_snake", "already_snake"),
    ("HTTPStatus", "http_status"), ("id", "id"), ("address2Line", "address2_line"), ("__", ""),
])
def test_snake_case(name, expected):
    assert snake_case(name) == expected


# ----------------------------------------------------------------------------
# Full table names: database.schema.table for Postgres only
# ----------------------------------------------------------------------------

@pytest.mark.parametrize("names, missing", [
    ({"database": "db", "table": "t"}, "source.schema"),
    ({"schema": "s", "table": "t"}, "source.database"),
    ({"database": "db", "schema": "s"}, "source.table"),
    ({}, "source.database, source.schema, source.table"),
])
def test_postgres_contracts_name_database_schema_and_table(write_contract, names, missing):
    path = write_contract({"id": {"type": "int4"}}, type="postgres", **names)
    with pytest.raises(SchemaError, match=f"postgres contracts name their table in full - {missing} required"):
        load_contract(path)


def test_the_full_name_is_on_the_contract(write_contract):
    contract = load_contract(write_contract({"id": {"type": "int4"}}, type="postgres",
                                            database="db", schema="s", table="t"))
    assert (contract.database, contract.schema, contract.table) == ("db", "s", "t")


def test_only_postgres_contracts_have_a_schema(write_contract):
    path = write_contract({"id": {"type": "int"}}, type="mysql", database="amtdb", schema="amtdb", table="t")
    with pytest.raises(SchemaError, match="source.schema is only for \\['postgres'\\] contracts - mysql tables have "
                                          "no schema level"):
        load_contract(path)
