"""include/sync/errors.py - which failures fail at once, and which keep their retries."""

import psycopg2.errors as pg
import pytest
import requests

from include.connectors.base import ConnectorConnectionError, ConnectorError, ConnectorValidationError
from include.loaders.config import PipelineConfigError
from include.models import SchemaError
from include.sync.errors import not_retryable


def _http(status):
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(f"{status}", response=response)


class OperationalError(Exception):
    """Stands in for a driver's DB-API OperationalError (matched by class name, as the real ones are)"""


class MySQLOperationalError(OperationalError):
    pass


def _pg_operational(pgcode):
    e = OperationalError("refused")
    e.pgcode = pgcode
    return e


@pytest.mark.parametrize("exc", [
    pg.CardinalityViolation("ON CONFLICT DO UPDATE command cannot affect row a second time"),
    pg.UniqueViolation("duplicate key"),
    pg.NotNullViolation("null value in column"),
    pg.UndefinedColumn("column does not exist"),
    pg.InsufficientPrivilege("permission denied"),
    pg.InvalidTextRepresentation("invalid input syntax"),
    _pg_operational("28P01"),  # Password authentication failed
    _pg_operational("3D000"),  # Database does not exist
    MySQLOperationalError(1044, "Access denied for user to database 'quotes_test'"),
    MySQLOperationalError(1045, "Access denied for user"),
    PipelineConfigError("bad config"),
    SchemaError("bad contract"),
    ConnectorValidationError("unknown stream"),
    ValueError("REST Countries: expected {data: {objects: [...]}}"),
    KeyError("missing"),
    _http(400), _http(401), _http(403), _http(404),
])
def test_fails_at_once(exc):
    assert not_retryable(exc)


@pytest.mark.parametrize("exc", [
    _pg_operational("57P01"),  # Admin shutdown - the server restarted
    _pg_operational(None),  # Connection lost, no SQLSTATE
    pg.DeadlockDetected("deadlock"),
    pg.QueryCanceled("statement timeout"),
    MySQLOperationalError(2003, "Can't connect to MySQL server"),
    MySQLOperationalError(1213, "Deadlock found"),
    requests.ConnectionError("connection reset"),
    requests.Timeout("read timed out"),
    _http(408), _http(429), _http(500), _http(503),
    ConnectorConnectionError("MySQL: can't reach db:3306"),
    RuntimeError("something unexpected"),
    OSError("disk"),
])
def test_keeps_its_retries(exc):
    assert not_retryable(exc) is None


def test_a_wrapped_error_is_seen_through_raise_from():
    try:
        try:
            raise pg.UniqueViolation("duplicate key")
        except pg.UniqueViolation as inner:
            raise RuntimeError("load failed") from inner
    except RuntimeError as outer:
        assert "the database rejected" in not_retryable(outer)


def test_an_error_merely_being_handled_does_not_count():
    try:
        try:
            raise KeyError("looked up and handled")
        except KeyError:
            raise requests.ConnectionError("connection reset")  # noqa: B904 - the point of the test
    except requests.ConnectionError as e:
        assert not_retryable(e) is None


def test_a_connectors_verdict_wins_over_the_driver_error_it_wraps():
    def wrapped(outer, inner):
        try:
            try:
                raise inner
            except Exception as e:
                raise outer from e
        except Exception as e:
            return e

    # The connector knows a dropped Kafka delivery is passing, whatever the driver raised
    assert not_retryable(wrapped(ConnectorConnectionError("not delivered"), pg.UniqueViolation("x"))) is None
    # ...and that a missing database is final, though the driver calls it an OperationalError
    assert not_retryable(wrapped(ConnectorValidationError("database doesn't exist"), _pg_operational(None)))


def test_the_reason_names_the_side():
    assert not_retryable(ConnectorValidationError("bad", side="destination")).startswith(
        "ConnectorValidationError (destination): ")


def test_connectors_never_raise_the_base_class():
    """Every connector error says whether a retry can help - a bare ConnectorError would say nothing"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[3] / "include"
    offenders = [f"{p.relative_to(root)}:{n}" for p in root.rglob("*.py")
                 for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
                 if "raise ConnectorError(" in line]
    assert offenders == []


def test_side_must_be_source_or_destination():
    with pytest.raises(ValueError, match="side must be one of"):
        ConnectorError("x", side="sink")
