# dags/etl/etl_factory.py
"""
Builds every config-driven DAG from include/configs/ - one DAG per (block × frequency_tier),
one task per table:

    include/configs/<source system>.yml, block <name>  →  DAG <name>__<tier>
    include/configs/apis/<api>.yml (API sources)

A block that fails validation doesn't stop the others: it becomes <name>__config_error, a DAG
tagged config-error whose Docs tab (and only task) show what's wrong.

Add pipelines in YAML (format: include/loaders/config.py), not here. Parsing reads YAML only.
"""

from datetime import timedelta

import pendulum

try:  # Airflow 3
    from airflow.sdk import dag, task
except ImportError:  # Airflow 2
    from airflow.decorators import dag, task

from include.adapters.airflow import config_error_doc, dag_doc, sync_table_task
from include.loaders.config import DagSpec, PipelineConfigError, group_by_dag, load_pipelines

DEFAULT_ARGS = {"owner": "data-eng", "retries": 2, "retry_delay": timedelta(minutes=5),
                "retry_exponential_backoff": True}
START_DATE = pendulum.datetime(2025, 1, 1)


@task
def sync_table(spec: dict) -> dict:
    """One table end to end - extract → transforms → load → state, streamed in batches (include.sync.run)"""
    return sync_table_task(spec)


@task(retries=0)
def config_error(message: str) -> None:
    raise PipelineConfigError(message)


def create_etl_dag(spec: DagSpec):
    """One pipeline block × frequency tier (see group_by_dag) → a DAG with one task per table"""
    @dag(
        dag_id=spec.dag_id,
        description=(spec.description or "").strip()[:200] or None,
        doc_md=dag_doc(spec),
        schedule=spec.cron,
        start_date=pendulum.datetime(2025, 1, 1, tz=spec.timezone),  # tz = cron timezone
        catchup=False,
        max_active_runs=1,  # Never overlap runs of the same pipeline/tier
        dagrun_timeout=timedelta(seconds=spec.timeout_seconds) if spec.timeout_seconds else None,
        default_args=DEFAULT_ARGS,
        tags=spec.tags,
    )
    def pipeline():
        for table in spec.tables:  # TableSpec; a dict only as the task argument (JSON)
            sync_table.override(task_id=table.task_id)(table.to_dict())

    return pipeline()


def create_error_dag(dag_id: str, key: str, messages: list):
    """A block (or file) that failed validation → a DAG whose Docs and only task show why"""
    @dag(
        dag_id=dag_id,
        description=f"Invalid pipeline config: {key}",
        doc_md=config_error_doc(key, messages),
        schedule=None,
        start_date=START_DATE,
        catchup=False,
        default_args=DEFAULT_ARGS,
        tags=["config-error"],
    )
    def broken():
        config_error("\n".join(messages))

    return broken()


_loaded = load_pipelines()
for _dag_spec in group_by_dag(_loaded.specs):
    globals()[_dag_spec.dag_id] = create_etl_dag(_dag_spec)
for _key, _messages in _loaded.errors.items():
    globals()[f"{_key}__config_error"] = create_error_dag(f"{_key}__config_error", _key, _messages)
