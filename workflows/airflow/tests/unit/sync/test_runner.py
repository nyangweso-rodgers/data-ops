"""include/sync/runner.py: one TableSpec end to end with in-memory source, sink and state - no databases."""

from dataclasses import replace
from datetime import datetime, timezone

import pytest

from include import sync
from include.connectors.base import (
    ConnectorConnectionError,
    ConnectorValidationError,
    SinkConnector,
    SourceConnector,
    TableDriftError,
)
from include.loaders.config import EndpointSpec, TableSpec
from include.loaders.schema import SYNC_AT_COLUMN
from include.sync import runner
from include.sync.keys import DuplicateKeyError
from include.sync.state import SyncState
from include.transforms import TransformError

SPEC = TableSpec(
    name="products",
    pipeline="etl_amtdb_to_postgres",
    config_file="mysql.yml",
    dag_id="etl_amtdb_to_postgres__daily",
    task_id="products",
    state_key="mysql.amtdb.products__to__postgres.amt.products",
    schema_path="mysql/amt/products.yml",
    frequency_tier="daily",
    write_mode="upsert",
    source=EndpointSpec("mysql", "src", "products", database="amtdb"),
    sink=EndpointSpec("postgres", "dst", "products", schema="amt"),
    incremental_key="updatedAt",
    column_naming="snake_case",
    batch_size=2,
    primary_key=["id"],
)


class FakeSource(SourceConnector):
    def __init__(self, batches, fail_after=None):
        super().__init__(None)
        self.batches, self.fail_after, self.requests, self.committed = batches, fail_after, [], False

    def commit(self):
        self.committed = True

    def read(self, request):
        self.requests.append(request)
        for i, batch in enumerate(self.batches):
            if self.fail_after is not None and i == self.fail_after:
                raise RuntimeError("source died")
            yield batch


class FakeSink(SinkConnector):
    def __init__(self):
        super().__init__(None)
        self.rows, self.finalized, self.closed, self.prepared = [], None, False, None

    def prepare(self, endpoint, schema, mode, primary_key):
        self.prepared = (endpoint, mode, primary_key)

    def write(self, rows):
        self.rows.extend(rows)
        return len(rows)

    def finalize(self, success):
        self.finalized = success

    def close(self):
        self.closed = True


class FakeState:
    def __init__(self, value=None):
        self.value, self.saved = value, None

    def load(self, key):
        return SyncState(key, "updatedAt", self.value, 0, None) if self.value is not None else None

    def save(self, key, incremental_key, value, rows):
        self.saved = (key, incremental_key, value, rows)


def _row(i, updated):
    """A row of the products contract (include/schemas/mysql/amt/products.yml)"""
    return {"id": i, "product": f"p{i}", "isRefurb": 0, "createdAt": updated, "updatedAt": updated}


def _run(spec=SPEC, state=None, source=None, sink=None):
    return sync.run(spec, get_conn=None, state_store=state if state is not None else FakeState(),
                    source=source or FakeSource([]), sink=sink or FakeSink())


def test_incremental_upsert_saves_max_watermark():
    t1, t2, t3 = (datetime(2026, 1, d) for d in (1, 2, 3))
    source, sink, state = FakeSource([[_row(1, t2), _row(2, t1)], [_row(3, t3)]]), FakeSink(), FakeState(t1)

    result = _run(state=state, source=source, sink=sink)

    request = source.requests[0]
    assert (request.last_value, request.inclusive, request.batch_size) == (t1, True, 2)
    assert result.rows_written == 3 and result.batches == 2 and not result.full_refresh
    assert state.saved == (SPEC.state_key, "updatedAt", t3, 3)
    assert sink.finalized is True and sink.closed
    # Contract columns renamed by column_naming, _sync_at filled
    assert set(sink.rows[0]) == {"id", "product", "is_refurb", "created_at", "updated_at", SYNC_AT_COLUMN}
    assert sink.rows[0]["updated_at"] == t2


def test_sink_gets_key_and_version_column_in_destination_names():
    sink = FakeSink()
    _run(sink=sink)
    endpoint, mode, primary_key = sink.prepared
    assert (mode, primary_key, endpoint.version_column) == ("upsert", ["id"], "updated_at")
    assert (endpoint.schema, endpoint.table) == ("amt", "products")

    sink = FakeSink()
    _run(spec=replace(SPEC, write_mode="append"), sink=sink)
    assert sink.prepared[0].version_column is None  # Only upserts compare versions


def test_one_sync_at_per_run():
    source = FakeSource([[_row(1, datetime(2026, 1, 1))], [_row(2, datetime(2026, 1, 2))]])
    sink = FakeSink()
    result = _run(source=source, sink=sink)
    assert {r[SYNC_AT_COLUMN] for r in sink.rows} == {result.sync_at}
    assert result.sync_at.tzinfo is timezone.utc
    assert result.to_dict()["sync_at"] == result.sync_at.isoformat()


def test_failure_finalizes_unsuccessfully_and_keeps_state():
    source = FakeSource([[_row(1, datetime(2026, 1, 5))], [_row(2, datetime(2026, 1, 6))]], fail_after=1)
    sink, state = FakeSink(), FakeState(datetime(2026, 1, 1))

    with pytest.raises(RuntimeError, match="source died"):
        _run(state=state, source=source, sink=sink)

    assert sink.finalized is False and sink.closed
    assert state.saved is None  # Next run re-reads from the old watermark
    assert source.committed is False  # e.g. Kafka offsets stay put


def test_source_commit_runs_after_successful_finalize():
    class OrderedSink(FakeSink):
        def finalize(self, success):
            assert not source.committed, "commit before finalize"
            super().finalize(success)

    source, sink = FakeSource([[_row(1, datetime(2026, 1, 2))]]), OrderedSink()
    _run(source=source, sink=sink)
    assert sink.finalized is True and source.committed is True


def test_no_rows_keeps_state():
    state = FakeState(datetime(2026, 1, 1))
    result = _run(state=state)
    assert result.rows_read == 0 and state.saved is None


def test_append_reads_exclusive_and_replace_ignores_state():
    append_source = FakeSource([])
    _run(spec=replace(SPEC, write_mode="append"), state=FakeState(datetime(2026, 1, 1)), source=append_source)
    assert append_source.requests[0].inclusive is False

    replace_source, state = FakeSource([[_row(1, datetime(2026, 1, 9))]]), FakeState(datetime(2026, 1, 1))
    _run(spec=replace(SPEC, write_mode="replace"), state=state, source=replace_source)
    assert replace_source.requests[0].last_value is None and state.saved is None


def test_filter_drops_rows_but_the_watermark_still_moves():
    spec = replace(SPEC, transforms=[{"filter_rows": {"column": "product", "not_equals": "p2"}}])
    source, sink, state = FakeSource([[_row(1, datetime(2026, 1, 1)), _row(2, datetime(2026, 1, 5))]]), \
        FakeSink(), FakeState()
    result = _run(spec=spec, state=state, source=source, sink=sink)
    assert [r["id"] for r in sink.rows] == [1] and result.rows_dropped == 1
    assert state.saved[2] == datetime(2026, 1, 5)  # Seen, even though filtered out


def test_hash_needs_the_salt_at_run_time(monkeypatch):
    monkeypatch.delenv("PII_HASH_SALT", raising=False)
    spec = replace(SPEC, transforms=[{"hash_columns": {"columns": ["product"]}}])
    with pytest.raises(TransformError, match="PII_HASH_SALT is not set - refusing to write unsalted hashes"):
        _run(spec=spec)

    monkeypatch.setenv("PII_HASH_SALT", "s3cret")
    sink = FakeSink()
    _run(spec=spec, source=FakeSource([[_row(1, datetime(2026, 1, 1))]]), sink=sink)
    assert len(sink.rows[0]["product"]) == 64 and sink.rows[0]["product"] != "p1"


def test_query_is_read_from_the_sql_folder(tmp_path, monkeypatch):
    (tmp_path / "amt").mkdir()
    (tmp_path / "amt" / "products.sql").write_text("SELECT * FROM products WHERE isRefurb = 0;\n")
    monkeypatch.setattr(runner, "SQL_ROOT", tmp_path)
    source = FakeSource([])
    _run(spec=replace(SPEC, source=replace(SPEC.source, query="amt/products.sql")), source=source)
    assert source.requests[0].endpoint.query == "SELECT * FROM products WHERE isRefurb = 0"


@pytest.mark.parametrize("overrides, message", [
    ({"incremental_key": "updated_at"}, "not an active source column"),  # Destination name, not the contract's
    ({"schema_path": "mysql/amt/nope.yml"}, "not found"),
])
def test_bad_spec_fails_before_any_connector_opens(overrides, message):
    source = FakeSource([])
    with pytest.raises(Exception, match=message):
        _run(spec=replace(SPEC, **overrides), source=source)
    assert source.requests == []


def test_incremental_key_needs_a_state_store():
    with pytest.raises(ValueError, match="incremental_key set but no state store"):
        sync.run(SPEC, get_conn=None, state_store=None, source=FakeSource([]), sink=FakeSink())


def test_api_contract_endpoint_reaches_the_source():
    spec = replace(SPEC, schema_path="apis/jira/issues.yml", incremental_key="updated_at", column_naming="source",
                   source=EndpointSpec("jira", "jira", "issues"))
    source = FakeSource([])
    _run(spec=spec, source=source)
    assert source.requests[0].api_endpoint == "/rest/api/3/search/jql"


class FailingSink(FakeSink):
    def __init__(self, error, on="write"):
        super().__init__()
        self.error, self.on = error, on

    def prepare(self, endpoint, schema, mode, primary_key):
        if self.on == "prepare":
            raise self.error
        super().prepare(endpoint, schema, mode, primary_key)

    def write(self, rows):
        raise self.error


class FailingSource(FakeSource):
    def __init__(self, error):
        super().__init__([])
        self.error = error

    def read(self, request):
        raise self.error
        yield  # A generator, as real sources are


@pytest.mark.parametrize("make_connectors, side", [
    (lambda e: (FailingSource(e), FakeSink()), "source"),
    (lambda e: (FakeSource([[_row(1, datetime(2026, 1, 1))]]), FailingSink(e)), "destination"),
    (lambda e: (FakeSource([]), FailingSink(e, on="prepare")), "destination"),
])
def test_a_connector_error_gets_the_side_it_came_from(make_connectors, side):
    error = ConnectorConnectionError("no answer")
    source, sink = make_connectors(error)
    with pytest.raises(ConnectorConnectionError) as raised:
        _run(source=source, sink=sink)
    assert raised.value is error and error.side == side


class KeyedSink(FakeSink):
    """A sink with one row per key (as Postgres with a PRIMARY KEY), that reports `synced` after the run"""

    def __init__(self, synced=None):
        super().__init__()
        self.synced, self.counted = synced, None

    def one_row_per_key(self, mode, primary_key):
        return bool(primary_key)

    def count_synced(self, sync_at):
        self.counted = sync_at
        return len(self.rows) if self.synced is None else self.synced


def test_a_batch_repeating_a_key_fails_before_the_write():
    t1 = datetime(2026, 1, 1)
    sink, state = KeyedSink(), FakeState()
    with pytest.raises(DuplicateKeyError, match=r"rows in batch 2 share a primary key \['id'\]: 2 ×2"):
        _run(state=state, source=FakeSource([[_row(1, t1)], [_row(2, t1), _row(2, t1)]]), sink=sink)
    assert [r["id"] for r in sink.rows] == [1]  # Batch 1 only
    assert sink.finalized is False and state.saved is None


def test_a_sink_that_keeps_versions_is_not_checked():
    t1 = datetime(2026, 1, 1)
    sink = FakeSink()  # one_row_per_key: False (e.g. BigQuery append, a Kafka topic)
    _run(source=FakeSource([[_row(2, t1), _row(2, t1)]]), sink=sink)
    assert len(sink.rows) == 2


def test_rows_collapsed_across_batches_fail_the_run_and_keep_the_watermark():
    t1, t2 = datetime(2026, 1, 1), datetime(2026, 1, 2)
    sink, state = KeyedSink(synced=1), FakeState()  # 2 rows written, 1 carries the run's _sync_at
    with pytest.raises(DuplicateKeyError, match="the run wrote 2 rows but only 1 carry its _sync_at"):
        _run(state=state, source=FakeSource([[_row(1, t1)], [_row(1, t2)]]), sink=sink)
    assert sink.finalized is True and state.saved is None  # The next run re-reads from the old watermark


def test_the_count_uses_the_runs_sync_at_and_only_runs_for_upserts():
    sink = KeyedSink()
    result = _run(source=FakeSource([[_row(1, datetime(2026, 1, 1))]]), sink=sink)
    assert sink.counted == result.sync_at

    sink = KeyedSink(synced=0)  # Would fail an upsert - append doesn't collapse rows, so it isn't counted
    _run(spec=replace(SPEC, write_mode="append"), source=FakeSource([[_row(1, datetime(2026, 1, 1))]]), sink=sink)
    assert sink.counted is None


def test_a_drifted_table_names_the_watermark_to_delete():
    drift = TableDriftError("orders no longer matches its contract:\n  - column 'id' is ...", side="destination")
    with pytest.raises(TableDriftError) as raised:
        _run(sink=FailingSink(drift, on="prepare"))
    assert str(raised.value).startswith("orders no longer matches its contract")
    assert f"the row state_key = '{SPEC.state_key}' of the sync-state table" in str(raised.value)
    assert f"make reset-table STATE_KEY={SPEC.state_key} shows the reset; add CONFIRM=yes" in str(raised.value)
    assert raised.value.__cause__ is drift and raised.value.side == "destination"


def test_a_drifted_replace_table_has_no_watermark_to_delete():
    drift = TableDriftError("orders no longer matches its contract", side="destination")
    with pytest.raises(TableDriftError, match="It has no watermark to delete"):
        _run(spec=replace(SPEC, write_mode="replace"), sink=FailingSink(drift, on="prepare"))


def test_a_side_the_connector_named_is_kept():
    error = ConnectorValidationError("bad", side="source")  # e.g. raised by a sink about its source's rows
    with pytest.raises(ConnectorValidationError):
        _run(source=FakeSource([[_row(1, datetime(2026, 1, 1))]]), sink=FailingSink(error))
    assert error.side == "source"
