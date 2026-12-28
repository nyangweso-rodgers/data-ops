# include/sync/errors.py
"""
Which failures are worth retrying - orchestrator-agnostic (the Airflow adapter turns a
non-retryable one into AirflowFailException, so the task fails at once instead of waiting
out its retries on an error that would only repeat).

    not_retryable(exc) → a short reason, or None when a retry may succeed

Connector errors say it themselves (include/connectors/base.py):
    - ConnectorValidationError - config, contract or data is wrong: not retried
    - ConnectorConnectionError - couldn't reach the system / no answer in time: retried
The first connector error in the chain decides, so a connector's verdict wins over the
driver error it wraps. For errors that aren't the connectors' own, the rules below apply.

Not retryable - the same input fails the same way every time:
    - the project's own errors: config, connection registry, contract, type mapping,
      transforms
    - plain ValueError / TypeError / KeyError - a value or the code is wrong
    - database errors of the DB-API kinds DataError, IntegrityError, ProgrammingError,
      NotSupportedError (bad value, duplicate key, missing table or column, no privilege)
    - Postgres refusing the login or the database (SQLSTATE class 28, 3D)
    - MySQL refusing the login or the database (1044, 1045, 1049)
    - HTTP 4xx answers other than 408 and 429 (bad request, bad key, not found)

Retryable - everything else: lost connections, timeouts, deadlocks, HTTP 408/429/5xx, and
any error not listed above (an unknown error keeps the retries it always had).

Every exception in the chain (raise ... from ...) is checked, so a wrapped error is still seen.
Classes are matched by name, so no database driver has to be importable here.
"""

from typing import Iterator, Optional

# The DB-API (PEP 249) error classes that mean "this statement or this data is wrong"
DBAPI_NOT_RETRYABLE = {"DataError", "IntegrityError", "ProgrammingError", "NotSupportedError"}
# The project's own errors - all describe a config, contract or code problem
PROJECT_ERRORS = {"PipelineConfigError", "ConnectionRegistryError", "SchemaError", "MappingError",
                  "TransformError", "ConnectorValidationError", "ParseError", "DuplicateKeyError"}
RETRYABLE_ERRORS = {"ConnectorConnectionError"}  # A connector's own verdict: worth another attempt
PG_REFUSED_CLASSES = ("28", "3D")  # SQLSTATE: invalid authorization, invalid catalog (database) name
MYSQL_REFUSED_CODES = {1044, 1045, 1049}  # Access denied to database, access denied (login), unknown database
HTTP_RETRYABLE = {408, 429}  # Request timeout, too many requests - every other 4xx is final


def not_retryable(exc: BaseException) -> Optional[str]:
    """Why retrying can't help, or None if it might"""
    for e in _chain(exc):
        if RETRYABLE_ERRORS & {cls.__name__ for cls in type(e).__mro__}:
            return None
        reason = _reason(e)
        if reason:
            return reason
    return None


def _reason(e: BaseException) -> Optional[str]:
    names = {cls.__name__ for cls in type(e).__mro__}
    kind = type(e).__name__

    if names & PROJECT_ERRORS:
        side = getattr(e, "side", None)
        return f"{kind}{f' ({side})' if side else ''}: a config, contract or data problem"

    status = getattr(getattr(e, "response", None), "status_code", None)
    if "HTTPError" in names and isinstance(status, int):
        if 400 <= status < 500 and status not in HTTP_RETRYABLE:
            return f"HTTP {status}: the API refused the request"
        return None

    if names & DBAPI_NOT_RETRYABLE and type(e).__module__.split(".")[0] != "builtins":
        return f"{kind}: the database rejected the statement or the data"

    if "OperationalError" in names:
        pgcode = getattr(e, "pgcode", None)
        if isinstance(pgcode, str) and pgcode.startswith(PG_REFUSED_CLASSES):
            return f"{kind} (SQLSTATE {pgcode}): Postgres refused the login or the database"
        code = e.args[0] if e.args else None
        if isinstance(code, int) and code in MYSQL_REFUSED_CODES:
            return f"{kind} ({code}): MySQL refused the login or the database"
        return None

    if type(e) in (ValueError, TypeError, KeyError):
        return f"{kind}: a wrong value or a code error"
    return None


def _chain(exc: BaseException) -> Iterator[BaseException]:
    seen, current = set(), exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__  # Explicit `raise ... from` only - not errors that were merely being handled
