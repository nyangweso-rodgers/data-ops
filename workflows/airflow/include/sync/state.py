# include/sync/state.py
"""
Incremental sync state (watermarks) - the Airflow counterpart of Dagster's
StateManager, which stores the same data in Dagster's kvs table.

Everything about the watermark in one place:
    max_watermark()          compute - the highest incremental_key value seen so far
    _serialize/_deserialize  encode  - typed value ↔ text column
    StateStore               store   - load / save / clear one row per state_key

State lives in its own table, written over a plain connection (never Airflow's ORM,
which Airflow 3 tasks can't use). The connection is `airflow_metadata_db`
(include/adapters/airflow.py: STATE_CONN_ID), the database Airflow itself uses in each environment.
The table sits in the connection's `schema` (`airflow`, beside Airflow's own tables), and the
schema is created on first use if it's missing. Airflow's migrations leave it alone:

    CREATE TABLE <schema>.dataflow_sync_state (
        state_key       TEXT PRIMARY KEY,   -- table spec state_key
        incremental_key TEXT,
        last_value      TEXT,               -- serialized, see _serialize()
        last_value_type TEXT,               -- datetime | date | decimal | int | float | str
        rows_synced     BIGINT,
        synced_at       TIMESTAMPTZ NOT NULL
    );
"""

import logging
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Dict, Iterable, Optional, Tuple

from include.connectors.postgres.client import create_schema, qualified

logger = logging.getLogger(__name__)

STATE_TABLE = "dataflow_sync_state"


def max_watermark(rows: Iterable[Dict[str, Any]], key: str, current: Any) -> Any:
    """Highest non-null value of `key` across rows and the current watermark"""
    values = [row[key] for row in rows if row.get(key) is not None]
    if current is not None:
        values.append(current)
    try:
        return max(values) if values else current
    except TypeError as e:  # e.g. naive vs aware datetimes
        raise TypeError(f"incremental_key '{key}' has values that can't be compared: {e}") from e


@dataclass(frozen=True)
class SyncState:
    state_key: str
    incremental_key: Optional[str]
    last_value: Any
    rows_synced: int
    synced_at: datetime


class StateStore:
    """
    Reads/writes watermarks through a DB-API (psycopg2) connection factory, in
    <schema>.dataflow_sync_state - the schema named, never search_path's choice.
    Each call opens and closes its own connection so a long sync never holds one.
    """

    def __init__(self, connect: Callable[[], Any], schema: str):
        self._connect = connect
        self._schema = schema
        self._table = qualified(schema, STATE_TABLE)
        self._table_ready = False

    def load(self, state_key: str) -> Optional[SyncState]:
        self._ensure_table()
        with _closing(self._connect()) as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT incremental_key, last_value, last_value_type, rows_synced, synced_at "
                f"FROM {self._table} WHERE state_key = %s",
                (state_key,),
            )
            row = cur.fetchone()
        if not row:
            return None
        incremental_key, value, value_type, rows_synced, synced_at = row
        return SyncState(state_key, incremental_key, _deserialize(value, value_type), rows_synced, synced_at)

    def save(self, state_key: str, incremental_key: str, last_value: Any, rows_synced: int) -> None:
        self._ensure_table()
        value, value_type = _serialize(last_value)
        with _closing(self._connect()) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    INSERT INTO {self._table} (state_key, incremental_key, last_value, last_value_type, rows_synced, synced_at)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (state_key) DO UPDATE SET
                        incremental_key = EXCLUDED.incremental_key,
                        last_value = EXCLUDED.last_value,
                        last_value_type = EXCLUDED.last_value_type,
                        rows_synced = EXCLUDED.rows_synced,
                        synced_at = EXCLUDED.synced_at
                    """,
                    (state_key, incremental_key, value, value_type, rows_synced, datetime.now(timezone.utc)),
                )
            conn.commit()
        logger.info("Saved state %s: %s=%r (%d rows)", state_key, incremental_key, last_value, rows_synced)

    def clear(self, state_key: str) -> None:
        """Force the next run to do a full read"""
        self._ensure_table()
        with _closing(self._connect()) as conn:
            with conn.cursor() as cur:
                cur.execute(f"DELETE FROM {self._table} WHERE state_key = %s", (state_key,))
            conn.commit()

    def _ensure_table(self) -> None:
        if self._table_ready:
            return
        with _closing(self._connect()) as conn:
            if create_schema(conn, self._schema):
                logger.info("Created schema %s for the sync state", self._schema)
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {self._table} (
                        state_key TEXT PRIMARY KEY,
                        incremental_key TEXT,
                        last_value TEXT,
                        last_value_type TEXT,
                        rows_synced BIGINT,
                        synced_at TIMESTAMPTZ NOT NULL
                    )
                    """
                )
            conn.commit()
        self._table_ready = True


class _closing:
    """contextlib.closing that also works for psycopg2 connections (whose own __exit__ doesn't close)"""

    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, *exc):
        self.conn.close()
        return False


def _serialize(value: Any) -> Tuple[Optional[str], str]:
    # bool before int (bool is a subclass of int); datetime before date (same reason)
    if value is None:
        return None, "null"
    if isinstance(value, bool):
        raise TypeError("Boolean watermarks are not supported")
    if isinstance(value, datetime):
        return value.isoformat(), "datetime"
    if isinstance(value, date):
        return value.isoformat(), "date"
    if isinstance(value, Decimal):
        return str(value), "decimal"
    if isinstance(value, int):
        return str(value), "int"
    if isinstance(value, float):
        return repr(value), "float"
    if isinstance(value, str):
        return value, "str"
    raise TypeError(f"Unsupported watermark type {type(value).__name__}")


def _deserialize(value: Optional[str], value_type: str) -> Any:
    if value is None or value_type == "null":
        return None
    parsers = {
        "datetime": datetime.fromisoformat,
        "date": date.fromisoformat,
        "decimal": Decimal,
        "int": int,
        "float": float,
        "str": str,
    }
    if value_type not in parsers:
        raise ValueError(f"Unknown state value type '{value_type}'")
    return parsers[value_type](value)
