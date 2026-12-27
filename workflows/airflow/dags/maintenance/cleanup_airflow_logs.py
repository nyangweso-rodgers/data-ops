# dags/maintenance/cleanup_airflow_logs.py
"""
Keeps the local Airflow logs folder bounded by age and total size - logic in include/maintenance/logs.py.

Tuned per environment via env vars (docker-compose-airflow.*.yml):
    AIRFLOW_LOG_MAX_SIZE_MB      cap for the whole logs folder (default 1024)
    AIRFLOW_LOG_RETENTION_DAYS   delete anything older (default 14)

Scope: the logs folder as the worker that runs the task sees it. In dev that is every log
(docker-compose shares one logs/ volume); in prod, task logs go to S3 and this cleans what
stays local, e.g. scheduler logs (docs/architecture.md). Several workers with their own
log folders would each need their own cleanup - this only reaches the folder it can see.

Not paused on creation: dev pauses new DAGs by default, which would silently
disable cleanup (how the 2025 backlog built up).
"""

import os
from datetime import timedelta
from pathlib import Path

import pendulum

try:  # Airflow 3
    from airflow.sdk import dag, task
except ImportError:  # Airflow 2
    from airflow.decorators import dag, task

from include.maintenance.logs import MB, cleanup_logs

LOG_DIR = Path(os.getenv("AIRFLOW__LOGGING__BASE_LOG_FOLDER", "/opt/airflow/logs"))
MAX_SIZE_MB = int(os.getenv("AIRFLOW_LOG_MAX_SIZE_MB", "1024"))
RETENTION_DAYS = float(os.getenv("AIRFLOW_LOG_RETENTION_DAYS", "14"))


@dag(
    dag_id="airflow_log_cleanup",
    description=f"Keep local logs under {MAX_SIZE_MB} MB and {RETENTION_DAYS:g} days",
    schedule="@hourly",
    start_date=pendulum.datetime(2025, 4, 20, tz="UTC"),
    catchup=False,
    max_active_runs=1,
    is_paused_upon_creation=False,
    default_args={"owner": "data-eng", "retries": 1, "retry_delay": timedelta(minutes=5)},
    tags=["maintenance"],
)
def airflow_log_cleanup():
    @task
    def cleanup_airflow_logs() -> str:
        """Delete by age, then oldest-first down to 80% of the cap; cleanup_logs logs the summary"""
        return cleanup_logs(LOG_DIR, max_bytes=MAX_SIZE_MB * MB, retention_days=RETENTION_DAYS).summary()

    cleanup_airflow_logs()


airflow_log_cleanup()
