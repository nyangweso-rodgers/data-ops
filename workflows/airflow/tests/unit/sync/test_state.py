"""include/sync/state.py: watermark maths and the typed value ↔ text encoding the state table stores."""

from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from include.sync.state import StateStore, _deserialize, _serialize, max_watermark


@pytest.mark.parametrize("value", [
    datetime(2026, 1, 2, 3, 4, 5, 678000, tzinfo=timezone.utc), datetime(2026, 1, 2, 3, 4, 5),
    date(2026, 1, 2), Decimal("12.50"), 42, 1.5, "abc", None,
])
def test_state_value_roundtrip(value):
    restored = _deserialize(*_serialize(value))
    assert restored == value and type(restored) is type(value)


def test_max_watermark_ignores_nulls_and_keeps_the_current():
    rows = [{"v": 3}, {"v": None}, {}, {"v": 7}]
    assert max_watermark(rows, "v", 5) == 7
    assert max_watermark(rows, "v", 9) == 9
    assert max_watermark([{"v": None}], "v", None) is None


def test_max_watermark_names_the_key_when_values_dont_compare():
    rows = [{"v": datetime(2026, 1, 1)}, {"v": datetime(2026, 1, 2, tzinfo=timezone.utc)}]
    with pytest.raises(TypeError, match="incremental_key 'v' has values that can't be compared"):
        max_watermark(rows, "v", None)


class _Cursor:
    def __init__(self, log, schemas):
        self.log, self.schemas, self._row = log, schemas, None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.log.append(" ".join(sql.split()))
        if "information_schema.schemata" in sql:
            self._row = (1,) if params[0] in self.schemas else None
        elif sql.lstrip().startswith("CREATE SCHEMA"):
            self.schemas.add("airflow")

    def fetchone(self):
        return self._row


class _Conn:
    def __init__(self, log, schemas):
        self.log, self.schemas = log, schemas

    def cursor(self):
        return _Cursor(self.log, self.schemas)

    def commit(self):
        self.log.append("COMMIT")

    def close(self):
        pass


def test_state_table_lives_in_the_named_schema_created_if_missing():
    log, schemas = [], set()
    store = StateStore(lambda: _Conn(log, schemas), schema="airflow")
    store.clear("k")
    assert 'CREATE SCHEMA IF NOT EXISTS "airflow"' in log
    assert any(s.startswith('CREATE TABLE IF NOT EXISTS "airflow"."dataflow_sync_state"') for s in log)
    assert 'DELETE FROM "airflow"."dataflow_sync_state" WHERE state_key = %s' in log

    log.clear()
    StateStore(lambda: _Conn(log, schemas), schema="airflow").clear("k")  # Schema exists now: not re-created
    assert not any(s.startswith("CREATE SCHEMA") for s in log)
