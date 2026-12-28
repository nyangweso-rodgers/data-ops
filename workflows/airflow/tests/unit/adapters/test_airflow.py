"""include/adapters/airflow.py - the parts that run without Airflow: DAG docs and the task body's spec handling."""

import subprocess
import sys
import types
from dataclasses import replace
from pathlib import Path

import pytest

from include.adapters import airflow as adapter
from include.connectors.base import ConnParams
from include.loaders.config import group_by_dag, load_table_specs

PROJECT = Path(__file__).resolve().parents[3]


def test_only_the_adapter_layer_may_import_airflow():
    """Import the core and the adapter in a clean interpreter: no airflow module may load"""
    code = ("import sys, include.adapters.airflow, include.adapters.ops, include.sync, include.loaders.config, "
            "include.transforms, "
            "include.connectors.registry, include.maintenance.logs; "
            "print(sorted(m for m in sys.modules if m == 'airflow' or m.startswith('airflow.')))")
    out = subprocess.run([sys.executable, "-c", code], cwd=PROJECT, capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"


def test_dag_doc_lists_every_table():
    dag = group_by_dag(load_table_specs())[0]
    doc = adapter.dag_doc(dag)
    assert doc.startswith(f"### {dag.dag_id}")
    assert f"`include/configs/{dag.config_file}`" in doc and "`dags/etl/etl_factory.py`" in doc
    rows = [line for line in doc.splitlines() if line.startswith("| ") and not line.startswith("| task")]
    assert [r.split(" | ")[0].lstrip("| ") for r in rows] == [t.task_id for t in dag.tables]


def test_config_error_doc_shows_every_message():
    doc = adapter.config_error_doc("etl_x", ["first problem", "second problem"])
    assert doc.startswith("### Invalid pipeline config: `etl_x`")
    assert "first problem\nsecond problem" in doc


def test_sync_table_task_runs_the_typed_spec(monkeypatch):
    calls = []

    class Result:
        def to_dict(self):
            return {"rows_written": 1}

    def fake_run(spec, get_conn, state_store):
        calls.append((spec, get_conn, state_store))
        return Result()

    monkeypatch.setattr("include.sync.run", fake_run)
    monkeypatch.setattr(adapter, "conn_params", lambda conn_id: ConnParams(conn_id=conn_id))
    monkeypatch.setenv("AIRFLOW_DB_SCHEMA", "airflow")  # Set per environment by the deploy file
    spec = next(s for s in load_table_specs() if s.incremental_key)

    assert adapter.sync_table_task(spec.to_dict()) == {"rows_written": 1}
    adapter.sync_table_task(replace(spec, incremental_key=None).to_dict())

    (first, get_conn, store), (second, _, no_store) = calls
    assert first == spec
    conn = get_conn("sc_mysql_amtdb")  # Every connection the task opens is labelled with the task
    assert (conn.conn_id, conn.session_label) == ("sc_mysql_amtdb", f"airflow:{spec.dag_id}.{spec.task_id}")
    assert store is not None and no_store is None  # State only for incremental tables (connects lazily)
    assert store._table == '"airflow"."dataflow_sync_state"'  # In Airflow's schema (AIRFLOW_DB_SCHEMA), named
    assert second.incremental_key is None


class AirflowFailException(Exception):
    """Stands in for airflow.sdk.exceptions.AirflowFailException - Airflow isn't installed for unit tests"""


@pytest.fixture
def fake_airflow(monkeypatch):
    module = types.ModuleType("airflow.sdk.exceptions")
    module.AirflowFailException = AirflowFailException
    monkeypatch.setitem(sys.modules, "airflow", types.ModuleType("airflow"))
    monkeypatch.setitem(sys.modules, "airflow.sdk", types.ModuleType("airflow.sdk"))
    monkeypatch.setitem(sys.modules, "airflow.sdk.exceptions", module)


def _failing_task(monkeypatch, error):
    def fake_run(spec, get_conn, state_store):
        raise error

    monkeypatch.setattr("include.sync.run", fake_run)
    monkeypatch.setattr(adapter, "conn_params", lambda conn_id: ConnParams(conn_id=conn_id))
    spec = next(s for s in load_table_specs() if not s.incremental_key)
    return lambda: adapter.sync_table_task(spec.to_dict())


def test_an_error_a_retry_cant_fix_fails_the_task_at_once(monkeypatch, fake_airflow):
    error = ValueError("REST Countries: expected {data: {objects: [...]}}")
    with pytest.raises(AirflowFailException, match="Not retried - ValueError: a wrong value") as raised:
        _failing_task(monkeypatch, error)()
    assert raised.value.__cause__ is error  # The original error and its traceback stay in the log


def test_a_passing_error_is_raised_as_is_to_be_retried(monkeypatch, fake_airflow):
    error = ConnectionResetError("connection reset by peer")
    with pytest.raises(ConnectionResetError):
        _failing_task(monkeypatch, error)()
