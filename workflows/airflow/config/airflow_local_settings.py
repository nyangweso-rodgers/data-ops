# config/airflow_local_settings.py
"""
Cluster policies - checks every DAG while it is parsed.

Airflow imports this module by name; $AIRFLOW_HOME/config is on sys.path, so
it is picked up from here with no extra setting.

dag_policy rejects a DAG (it shows up as an import error) unless:
    - it has at least one tag
    - every task has an owner other than Airflow's default ([operators] default_owner, "airflow")
      - set it once with default_args={"owner": "<team>"}
"""

from typing import List

from airflow.exceptions import AirflowClusterPolicyViolation


def dag_policy(dag) -> None:
    problems = _problems(dag)
    if problems:
        raise AirflowClusterPolicyViolation(f"DAG {dag.dag_id!r} ({dag.fileloc}): " + "; ".join(problems))


def _problems(dag) -> List[str]:
    from airflow.configuration import conf

    default_owner = conf.get("operators", "default_owner", fallback="airflow")
    problems = []
    if not dag.tags:
        problems.append("no tags - add tags=[...]")
    unowned = sorted(t.task_id for t in dag.tasks if not (t.owner or "").strip() or t.owner == default_owner)
    if unowned:
        problems.append(f"tasks without an owner (or the default {default_owner!r}): {unowned} - "
                        "set default_args={'owner': '<team>'}")
    return problems
