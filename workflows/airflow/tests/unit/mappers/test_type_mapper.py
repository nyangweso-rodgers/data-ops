"""include/mappers/type_mapper.py: explicit pair tables - unmapped types fail loudly, never guessed."""

import pytest

from include.mappers import type_mapper as mapper


@pytest.mark.parametrize("type_name, expected", [
    ("DECIMAL(10, 2)", ("decimal", ("10", "2"))),
    ("int(11) unsigned zerofill", ("int unsigned", ("11",))),
    ("timestamp(3) with time zone", ("timestamp with time zone", ("3",))),
    ("  VarChar(255) ", ("varchar", ("255",))),
])
def test_parse(type_name, expected):
    assert mapper.parse(type_name) == expected


@pytest.mark.parametrize("source, type_name, sink, nullable, primary_key, expected", [
    ("mysql", "int", "postgres", False, True, ("integer", False)),
    ("mysql", "varchar(50)", "postgres", True, False, ("varchar(50)", True)),
    ("mysql", "tinyint(1)", "postgres", True, False, ("boolean", True)),  # MySQL flag
    ("mysql", "tinyint", "clickhouse", True, False, ("Nullable(Int16)", True)),
    ("mysql", "int", "clickhouse", True, True, ("Int32", False)),  # Keys are never Nullable
    ("postgres", "_int4", "clickhouse", True, False, ("Array(Int32)", False)),  # Arrays can't be Nullable
    ("postgres", "_int4", "bigquery", False, False, ("ARRAY<INT64>", True)),  # REPEATED can't be NOT NULL
    ("postgres", "uuid", "postgres", True, False, ("uuid", True)),
    ("quotes_api", "string", "mysql", True, False, ("text", True)),
    ("quotes_api", "string", "mysql", False, True, ("varchar(255)", False)),  # MySQL can't key TEXT
    ("quotes_api", "string_list", "mysql", False, False, ("json", False)),
    ("ccs_api", "flag", "clickhouse", True, False, ("Nullable(Bool)", True)),  # A flag is a Bool everywhere
])
def test_map_type(source, type_name, sink, nullable, primary_key, expected):
    result = mapper.map_type(source, type_name, sink, nullable, primary_key)
    assert (result.type, result.nullable) == expected


@pytest.mark.parametrize("args, message", [
    (("mysql", "geometry", "postgres"), "type 'geometry' is missing from MYSQL_TO_POSTGRES - add 'geometry'"),
    (("mysql", "int", "s3"), "no type mapping from mysql to s3 - add MYSQL_TO_S3"),
    (("postgres", "_int4[]", "postgres"), "nested arrays are not supported"),
])
def test_unmapped_fails_loudly(args, message):
    with pytest.raises(mapper.MappingError, match=message):
        mapper.map_type(*args)


def test_sync_at_type_per_sink():
    assert {s: mapper.sync_at_type(s).type for s in mapper.SINKS} == {
        "bigquery": "TIMESTAMP", "clickhouse": "Nullable(DateTime64(6, 'UTC'))", "mysql": "datetime(6)",
        "postgres": "timestamptz"}
    with pytest.raises(mapper.MappingError, match="no _sync_at type for s3"):
        mapper.sync_at_type("s3")


def test_string_length_for_transforms():
    assert mapper.string_length("mysql", "varchar(255)") == (True, 255)
    assert mapper.string_length("mysql", "text") == (True, None)
    assert mapper.string_length("mysql", "int") == (False, None)


def test_tables_of_one_source_list_the_same_types():
    """_check_tables runs at import; this keeps it honest if someone weakens it"""
    for source in mapper.SOURCES:
        keys = [{k.removesuffix("()") for k in table} for (s, _), table in mapper.TYPE_MAPS.items() if s == source]
        assert all(k == keys[0] for k in keys), source


def test_every_api_type_has_a_parser():
    """API values arrive as JSON: each type an API table maps must be one include/parsers/ can parse"""
    from include.parsers import PARSERS

    for (source, _), table in mapper.TYPE_MAPS.items():
        if source.endswith(mapper.PARSED_SOURCE_SUFFIX):
            assert {k.removesuffix("()") for k in table} <= set(PARSERS), source
