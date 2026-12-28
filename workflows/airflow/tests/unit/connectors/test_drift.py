"""connectors/base.check_drift: an existing table vs its contract - forward-compatible only."""

import pytest

from include.connectors.base import ConnectorValidationError, TableDriftError, TableLayout, check_drift

TABLE = TableLayout({"id": "bigint", "name": "text", "_sync_at": "timestamp with time zone"}, ("id",))


def test_a_table_that_matches_its_contract_passes():
    check_drift("t", TABLE, TABLE)


def test_a_new_contract_column_is_not_drift():
    """The sink adds it after the check - contracts may grow"""
    check_drift("t", TABLE, TableLayout({**TABLE.columns, "email": "text"}, ("id",)))


def test_a_changed_type_fails():
    contract = TableLayout({**TABLE.columns, "name": "integer"}, ("id",))
    with pytest.raises(TableDriftError, match="column 'name' is text in the table, integer in the contract"):
        check_drift('"public"."t"', TABLE, contract)


def test_a_column_the_contract_no_longer_has_fails():
    """A rename looks like a removed column plus a new one: the removed one is what fails"""
    contract = TableLayout({"id": "bigint", "full_name": "text", "_sync_at": "timestamp with time zone"}, ("id",))
    with pytest.raises(TableDriftError, match=r"columns the contract doesn't \(renamed or removed\): \['name'\]"):
        check_drift("t", TABLE, contract)


def test_a_changed_key_fails():
    with pytest.raises(TableDriftError, match=r"primary key is \['id'\] in the table, \['name'\] in the config"):
        check_drift("t", TABLE, TableLayout(TABLE.columns, ("name",)))


def test_a_sink_without_a_key_skips_the_key():
    check_drift("t", TableLayout(TABLE.columns), TableLayout(TABLE.columns))


def test_every_problem_is_listed_with_the_reload_fix():
    contract = TableLayout({"id": "text", "_sync_at": "timestamp with time zone"}, ("id", "name"), "ORDER BY")
    with pytest.raises(TableDriftError) as e:
        check_drift("db.t", TABLE, contract)
    message = str(e.value)
    assert message.startswith("db.t no longer matches its contract:\n  - column 'id' is bigint")
    assert "['name']" in message and "ORDER BY is ['id'] in the table" in message
    assert "drop the table, delete its watermark, and rerun" in message
    assert e.value.side == "destination"


def test_drift_is_never_retried():
    """A validation error - include/sync/errors.py fails the task at once"""
    from include.sync.errors import not_retryable

    assert issubclass(TableDriftError, ConnectorValidationError)
    with pytest.raises(TableDriftError) as e:
        check_drift("t", TABLE, TableLayout(TABLE.columns, ("name",)))
    assert not_retryable(e.value)
