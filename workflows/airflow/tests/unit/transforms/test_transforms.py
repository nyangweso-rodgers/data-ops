"""include/transforms/: config parsing, contract checks (parse time) and the built-in row transforms (run time)."""

import hashlib
import hmac
import sys
import types

import pytest

from include import transforms
from include.loaders.schema import load_schema
from include.transforms import TransformError
from include.transforms import pipeline as transforms_pipeline


@pytest.fixture
def schema(write_contract):
    path = write_contract({
        "id": {"type": "int"},
        "email": {"type": "varchar(255)"},
        "phone": {"type": "varchar(20)"},
        "status": {"type": "varchar(10)", "nullable": False},
        "note": {"type": "text"},
        "isTest": {"type": "tinyint"},
    }, primary_key=["id"])
    return load_schema(path, "postgres", primary_key=["id"])


# ----------------------------------------------------------------------------
# Parsing - no schema, no imports
# ----------------------------------------------------------------------------

def test_entry_forms():
    entries = transforms.parse_entries([
        {"nullify_columns": {"columns": ["a"]}},  # Built-in with options
        {"filter_rows": {"column": "a", "is_null": True}},
        "custom.amt.drop_test",  # Custom, no options
        {"custom.amt.drop_test": None},  # Custom, null options
    ])
    assert entries == [
        ("nullify_columns", {"columns": ["a"]}),
        ("filter_rows", {"column": "a", "is_null": True}),
        ("custom.amt.drop_test", {}),
        ("custom.amt.drop_test", {}),
    ]
    assert transforms.parse_entries(None) == []


@pytest.mark.parametrize("raw, message", [
    ({"hash_columns": {}}, "transforms must be a list"),
    ([42], "each transform must be a name or"),
    ([{"a": {}, "b": {}}], "each transform must be a name or"),
    (["Hash-Columns"], "invalid transform name"),
    (["shout"], "unknown transform 'shout'"),
    ([{"hash_columns": ["email"]}], "options must be a mapping"),
    ([{"hash_columns": {}}], r"hash_columns: missing options \['columns'\]"),
    ([{"hash_columns": {"columns": ["email"], "pepper": 1}}], "unknown options"),
    ([{"hash_columns": {"columns": []}}], "columns must be a non-empty list"),
    ([{"mask_columns": {"columns": ["email", "email"], "keep_last": 4, "char": "*"}}], "columns has duplicates"),
    ([{"mask_columns": {"columns": ["email"], "keep_last": -1, "char": "*"}}],
     "keep_last must be a non-negative integer"),
    ([{"mask_columns": {"columns": ["email"], "keep_last": 4, "char": "**"}}], "char must be a single character"),
    ([{"mask_columns": {"columns": ["email"], "keep_last": 4}}], "char"),  # No default mask character
    ([{"filter_rows": {"column": "a"}}], "needs exactly one condition"),
    ([{"filter_rows": {"column": "a", "equals": 1, "in": [1]}}], "needs exactly one condition"),
    ([{"filter_rows": {"column": "a", "in": 1}}], "in must be a list"),
    ([{"filter_rows": {"column": "a", "is_null": False}}], "is_null must be true"),
])
def test_bad_entries_rejected(raw, message):
    with pytest.raises(TransformError, match=message):
        transforms.parse_entries(raw)


# ----------------------------------------------------------------------------
# Against the contract (parse time) - never needs the hash salt
# ----------------------------------------------------------------------------

@pytest.mark.parametrize("raw, message", [
    ([{"hash_columns": {"columns": ["id"]}}], "column 'id' is int - only string columns"),
    ([{"hash_columns": {"columns": ["phone"]}}], "too short for a 64-character value"),
    ([{"mask_columns": {"columns": ["missing"], "keep_last": 4, "char": "*"}}],
     "'missing' is not an active source column"),
    ([{"nullify_columns": {"columns": ["status"]}}], "column 'status' is NOT NULL"),
    ([{"nullify_columns": {"columns": ["id"]}}], "column 'id' is in the table's primary_key"),
    ([{"filter_rows": {"column": "nope", "equals": 1}}], "'nope' is not an active source column"),
])
def test_contract_check_rejects(schema, raw, message):
    with pytest.raises(TransformError, match=message):
        transforms.check(raw, schema)


def test_contract_check_passes_without_salt(schema, monkeypatch):
    monkeypatch.delenv("PII_HASH_SALT", raising=False)
    mask = {"mask_columns": {"columns": ["phone"], "keep_last": 4, "char": "*"}}
    transforms.check([{"hash_columns": {"columns": ["email", "note"]}}, mask], schema)
    with pytest.raises(TransformError, match="PII_HASH_SALT is not set"):
        transforms.build([{"hash_columns": {"columns": ["email"]}}], schema)


# ----------------------------------------------------------------------------
# Built-ins (run time)
# ----------------------------------------------------------------------------

def test_builtins_in_order(schema, monkeypatch):
    monkeypatch.setenv("PII_HASH_SALT", "salt")
    pipe = transforms.build([
        {"filter_rows": {"column": "isTest", "equals": 0}},
        {"hash_columns": {"columns": ["email"]}},
        {"mask_columns": {"columns": ["phone"], "keep_last": 3, "char": "*"}},
        {"nullify_columns": {"columns": ["note"]}},
    ], schema)
    source_rows = [
        {"id": 1, "email": "a@x.io", "phone": "0712345678", "status": "ok", "note": "n", "isTest": 0},
        {"id": 2, "email": None, "phone": "12", "status": "ok", "note": "n", "isTest": 0},
        {"id": 3, "email": "t@x.io", "phone": "1", "status": "ok", "note": "n", "isTest": 1},
    ]
    rows = pipe.apply(source_rows)

    assert pipe.names == ["filter_rows", "hash_columns", "mask_columns", "nullify_columns"]
    assert [r["id"] for r in rows] == [1, 2]
    assert rows[0]["email"] == hmac.new(b"salt", b"a@x.io", hashlib.sha256).hexdigest()  # Deterministic: joins work
    assert rows[1]["email"] is None  # NULL stays NULL
    assert (rows[0]["phone"], rows[1]["phone"]) == ("*******678", "**")  # Too short to reveal anything
    assert rows[0]["note"] is None
    assert source_rows[0]["email"] == "a@x.io"  # The source's rows are never mutated


@pytest.mark.parametrize("condition, kept", [
    ({"equals": "ok"}, [1]), ({"not_equals": "ok"}, [2, 3]), ({"in": ["ok", "bad"]}, [1, 2]),
    ({"not_in": ["ok"]}, [2, 3]), ({"is_null": True}, [3]), ({"is_not_null": True}, [1, 2]),
])
def test_filter_conditions(schema, condition, kept):
    pipe = transforms.build([{"filter_rows": {"column": "note", **condition}}], schema)
    rows = [{"id": 1, "note": "ok"}, {"id": 2, "note": "bad"}, {"id": 3, "note": None}]
    assert [r["id"] for r in pipe.apply(rows)] == kept


def test_empty_pipeline_is_falsy_and_a_no_op(schema):
    pipe = transforms.build(None, schema)
    rows = [{"id": 1}]
    assert not pipe and pipe.apply(rows) is rows


# ----------------------------------------------------------------------------
# Custom modules
# ----------------------------------------------------------------------------

@pytest.fixture
def custom(tmp_path, monkeypatch):
    """Register include.transforms.custom.t.<name> without writing into the repo"""
    monkeypatch.setattr(transforms_pipeline, "CUSTOM_ROOT", tmp_path)

    def add(name, **functions):
        (tmp_path / "t").mkdir(exist_ok=True)
        (tmp_path / "t" / f"{name}.py").write_text("# stand-in - the module object is registered below\n")
        module = types.ModuleType(f"include.transforms.custom.t.{name}")
        for key, fn in functions.items():
            setattr(module, key, fn)
        monkeypatch.setitem(sys.modules, module.__name__, module)
        return f"custom.t.{name}"
    return add


def test_custom_transform_runs_with_options(schema, custom):
    name = custom("drop_ids", transform=lambda rows, ids: [r for r in rows if r["id"] not in ids])
    pipe = transforms.build([{name: {"ids": [2]}}], schema)
    assert [r["id"] for r in pipe.apply([{"id": 1}, {"id": 2}])] == [1]


def test_custom_check_runs_at_parse_time(schema, custom):
    def check(schema, column):
        schema.source_column(column)

    name = custom("needs_column", transform=lambda rows, column: rows, check=check)
    with pytest.raises(TransformError, match="'nope' is not an active source column"):
        transforms.check([{name: {"column": "nope"}}], schema)


def test_custom_module_rules(schema, custom):
    with pytest.raises(TransformError, match="must define transform"):
        transforms.build([custom("no_transform")], schema)
    adds = custom("adds", transform=lambda rows: [{**r, "extra": 1} for r in rows])
    with pytest.raises(TransformError, match=r"added columns \['extra'\]"):
        transforms.build([adds], schema).apply([{"id": 1}])
    nothing = custom("nothing", transform=lambda rows: None)
    with pytest.raises(TransformError, match="returned None"):
        transforms.build([nothing], schema).apply([{"id": 1}])


def test_missing_custom_module(schema, custom):
    transforms.check(["custom.t.not_written_yet"], schema)  # Parse time: skipped (the loader warns)
    with pytest.raises(TransformError, match="no module include.transforms.custom.t.not_written_yet"):
        transforms.build(["custom.t.not_written_yet"], schema)
