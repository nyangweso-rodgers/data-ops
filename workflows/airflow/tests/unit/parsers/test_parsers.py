"""include/parsers/: a raw JSON / text value → the Python value of its contract type."""

from datetime import date, datetime, timedelta, timezone

import pytest

from include.parsers import PARSERS, ParseError, parse


@pytest.mark.parametrize("type_name, value, expected", [
    ("string", "x", "x"),
    ("string", "", ""),
    ("integer", "42", 42),
    ("integer", "-7", -7),
    ("integer", 42, 42),
    ("number", "2.5", 2.5),
    ("number", 3, 3),
    ("boolean", "TRUE", True),
    ("boolean", "no", False),
    ("boolean", False, False),
    ("date", "2026-12-24", date(2026, 12, 24)),
    ("date", "2026-12-24T10:00:00Z", date(2026, 12, 24)),
    ("datetime", "2026-12-24 10:11:12", datetime(2026, 12, 24, 10, 11, 12)),
    ("timestamp", "2026-12-24T10:11:12Z", datetime(2026, 12, 24, 10, 11, 12, tzinfo=timezone.utc)),
    ("timestamp", "2026-01-02T03:04:05.000+0300",
     datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=3)))),
    ("string_list", ["KEN", "TZA"], ["KEN", "TZA"]),
    ("json", {"a": [1]}, {"a": [1]}),
])
def test_each_type(type_name, value, expected):
    assert parse(type_name, value) == expected


@pytest.mark.parametrize("type_name, value", [("integer", "4x"), ("number", "n/a"), ("boolean", "maybe")])
def test_a_value_that_does_not_parse_passes_on_for_the_sink_to_reject(type_name, value):
    assert parse(type_name, value) == value


@pytest.mark.parametrize("type_name", sorted(set(PARSERS) - {"string", "flag"}))
def test_an_empty_string_is_null_for_typed_columns(type_name):
    assert parse(type_name, "") is None


@pytest.mark.parametrize("type_name", [*PARSERS, None])
def test_none_stays_none(type_name):
    assert parse(type_name, None) is None


def test_an_untyped_column_passes_as_sent():
    assert parse(None, "42") == "42"


def test_a_type_without_a_parser_fails():
    with pytest.raises(ParseError, match="no parser for type 'bigint'"):
        parse("bigint", "1")


@pytest.mark.parametrize("value, expected", [(1, True), (0, False), ("1", True), ("0", False), (True, True)])
def test_flags_read_as_booleans(value, expected):
    assert parse("flag", value) is expected


@pytest.mark.parametrize("value", [2, "yes", "", -1])
def test_a_flag_outside_0_1_breaks_the_contract(value):
    with pytest.raises(ParseError, match="the contract's flag type takes 0 or 1"):
        parse("flag", value)


@pytest.mark.parametrize("value", [1798127568, 1798127568.0, "1798127568"])
def test_epoch_seconds_read_as_utc(value):
    assert parse("epoch_seconds", value) == datetime(2026, 12, 24, 15, 52, 48, tzinfo=timezone.utc)


@pytest.mark.parametrize("value", ["2026-12-24", True, "soon", [1]])
def test_epoch_seconds_outside_unix_seconds_break_the_contract(value):
    with pytest.raises(ParseError, match="the contract's epoch_seconds type takes Unix seconds"):
        parse("epoch_seconds", value)
