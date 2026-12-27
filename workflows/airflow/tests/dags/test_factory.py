"""DAG integrity: every file in dags/ imports cleanly; the factory builds one DAG per DagSpec, one task per table.

Needs Airflow installed - skipped otherwise (run inside the Airflow image: make test, or docker compose exec).
"""

from pathlib import Path

import pytest

pytest.importorskip("airflow")

from airflow.models import DagBag  # noqa: E402

from include.loaders.config import group_by_dag, load_pipelines  # noqa: E402

DAGS = Path(__file__).resolve().parents[2] / "dags"


@pytest.fixture(scope="module")
def dagbag():
    return DagBag(dag_folder=str(DAGS), include_examples=False)


def test_every_dag_file_imports_cleanly(dagbag):
    assert dagbag.import_errors == {}


def test_one_dag_per_dag_spec(dagbag):
    loaded = load_pipelines()
    assert loaded.errors == {}, "a broken block would show up as <block>__config_error"

    for spec in group_by_dag(loaded.specs):
        dag = dagbag.get_dag(spec.dag_id)
        assert dag is not None, spec.dag_id
        assert {t.task_id for t in dag.tasks} == {t.task_id for t in spec.tables}
        assert dag.max_active_runs == 1 and not dag.catchup
        assert set(spec.tags) <= set(dag.tags)
        assert dag.doc_md.startswith(f"### {spec.dag_id}")


def test_task_arguments_are_json_table_specs(dagbag):
    """What the scheduler stores for each task is TableSpec.to_dict() - JSON, rebuilt on the worker"""
    for spec in group_by_dag(load_pipelines().specs):
        dag = dagbag.get_dag(spec.dag_id)
        for table in spec.tables:
            task = dag.get_task(table.task_id)
            assert task.op_args == [table.to_dict()] or task.op_kwargs.get("spec") == table.to_dict()


def test_log_cleanup_dag(dagbag):
    dag = dagbag.get_dag("airflow_log_cleanup")
    assert [t.task_id for t in dag.tasks] == ["cleanup_airflow_logs"]
    assert "maintenance" in dag.tags and dag.max_active_runs == 1
