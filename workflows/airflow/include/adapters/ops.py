# include/adapters/ops.py
"""
Operator commands behind the Make targets - run inside the scheduler container:

    python -m include.adapters.ops trigger <dag_id>                     make trigger DAG=...
    python -m include.adapters.ops runs <dag_id>                        make runs DAG=...
    python -m include.adapters.ops task-log <dag_id> [--run R] [--task T]   make task-log DAG=... [RUN=...] [TASK=...]
    python -m include.adapters.ops reset-table <state_key> [--confirm]  make reset-table STATE_KEY=... [CONFIRM=yes]

trigger      starts a run (an unpaused DAG only) and follows it to the end: each task's state as
             it changes, then every task's result (rows read / written). Exit code 1 if it failed.
             Ctrl-C stops watching; the run carries on.
runs         the DAG's last runs: state, type, start, duration.
task-log     the latest attempt's log of each task in a run - the latest run unless --run.
reset-table  the full reload a drift or duplicate-key error asks for: drops the table's
             destination (and leftover staging tables) and deletes its watermark. Without
             --confirm it only shows what it would do. Refuses while the table's DAG is running.

Lives in adapters/ because it talks to Airflow (runs, task instances, the log folder).
"""

import argparse
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

POLL_SECONDS = 5  # How often trigger looks at the run
RUNS_SHOWN = 10  # Runs listed by `runs`
FINISHED = {"success", "failed"}


# ── trigger ────────────────────────────────────────────────────────────────────


def trigger(dag_id: str) -> int:
    _check_dag(dag_id, unpaused=True)
    run_id = f"manual__{datetime.now(timezone.utc).isoformat(timespec='seconds')}"
    subprocess.run(["airflow", "dags", "trigger", dag_id, "--run-id", run_id], check=True,
                   stdout=subprocess.DEVNULL)
    print(f"Triggered {dag_id}\n  run: {run_id}\n")
    try:
        seen = {}
        while True:
            run = _run(dag_id, run_id)
            for ti in run.get_task_instances():
                state = f"{ti.state or 'queued'}" + (f" (try {ti.try_number})" if ti.try_number > 1 else "")
                if seen.get(ti.task_id) != state:
                    seen[ti.task_id] = state
                    print(f"  {_now()}  {ti.task_id}: {state}")
            if str(run.state) in FINISHED:
                break
            time.sleep(POLL_SECONDS)
    except KeyboardInterrupt:
        print(f"\nStopped watching - the run carries on. Follow it with: make runs DAG={dag_id}")
        return 130

    print(f"\nRun {run.state}: {_duration(run.start_date, run.end_date)}")
    for ti in run.get_task_instances():
        print(f"  {ti.task_id}: {ti.state}, try {ti.try_number}, {_duration(ti.start_date, ti.end_date)}"
              f"{_result(ti)}")
    if str(run.state) != "success":
        print(f"\nLogs: make task-log DAG={dag_id} RUN={run_id}")
        return 1
    return 0


def _result(ti) -> str:
    """The sync task's summary (its return value) - rows read / written"""
    from airflow.models.xcom import XComModel
    from airflow.utils.session import create_session

    query = XComModel.get_many(run_id=ti.run_id, dag_ids=ti.dag_id, task_ids=ti.task_id, key="return_value")
    with create_session() as session:  # get_many builds the SELECT; the session runs it
        row = session.scalars(query.limit(1)).first()
        value = XComModel.deserialize_value(row) if row is not None else None
    if not isinstance(value, dict):
        return ""
    keys = ("rows_read", "rows_written", "full_refresh", "new_watermark")
    return " - " + ", ".join(f"{k} {value[k]}" for k in keys if k in value)


# ── runs ───────────────────────────────────────────────────────────────────────


def runs(dag_id: str) -> int:
    from airflow.models import DagRun

    _check_dag(dag_id)
    found = sorted(DagRun.find(dag_id=dag_id), key=_when, reverse=True)[:RUNS_SHOWN]
    if not found:
        print(f"{dag_id} has no runs yet - start one with: make trigger DAG={dag_id}")
        return 0
    print(f"{dag_id} - last {len(found)} runs, newest first\n")
    print(f"  {'run id':<44} {'state':<8} {'type':<10} {'started (UTC)':<20} duration")
    for run in found:
        started = run.start_date.strftime("%Y-%m-%d %H:%M:%S") if run.start_date else "-"
        print(f"  {run.run_id:<44} {str(run.state):<8} {str(run.run_type):<10} {started:<20} "
              f"{_duration(run.start_date, run.end_date)}")
    return 0


# ── task-log ───────────────────────────────────────────────────────────────────


def task_log(dag_id: str, run_id: Optional[str], task_id: Optional[str]) -> int:
    from airflow.configuration import conf
    from airflow.models import DagRun

    _check_dag(dag_id)
    if run_id:
        run = _run(dag_id, run_id)
    else:
        found = sorted(DagRun.find(dag_id=dag_id), key=_when, reverse=True)
        if not found:
            sys.exit(f"{dag_id} has no runs yet")
        run = found[0]
    instances = run.get_task_instances()
    if task_id:
        instances = [ti for ti in instances if ti.task_id == task_id]
        if not instances:
            tasks = sorted(ti.task_id for ti in run.get_task_instances())
            sys.exit(f"{dag_id} run {run.run_id} has no task {task_id!r} - its tasks: {tasks}")

    base = Path(conf.get("logging", "base_log_folder"))
    for ti in instances:
        folder = base / f"dag_id={dag_id}" / f"run_id={run.run_id}" / f"task_id={ti.task_id}"
        attempts = sorted(folder.glob("**/attempt=*.log"), key=_attempt_number)
        print(f"===== {ti.task_id} - run {run.run_id}, state {ti.state}")
        if not attempts:
            print("  (no log yet - the task hasn't started)\n")
            continue
        latest = attempts[-1]
        others = f" (of {len(attempts)}; earlier attempts are next to it)" if len(attempts) > 1 else ""
        print(f"----- {latest.name}{others}\n")
        print(latest.read_text(encoding="utf-8", errors="replace"))
    return 0


def _attempt_number(path: Path) -> int:
    return int(path.stem.split("=", 1)[1])


# ── reset-table ────────────────────────────────────────────────────────────────


def reset_table(state_key: str, confirm: bool) -> int:
    from dataclasses import replace

    from include.adapters.airflow import STATE_CONN_ID, conn_params, state_schema_name
    from include.connectors import registry
    from include.connectors.base import Endpoint
    from include.connectors.postgres.client import connect
    from include.loaders.config import load_pipelines
    from include.sync.state import StateStore

    specs = [s for s in load_pipelines().specs if s.state_key == state_key]
    if not specs:
        keys = sorted(s.state_key for s in load_pipelines().specs)
        sys.exit(f"No enabled table has state_key {state_key!r}. The state keys:\n  " + "\n  ".join(keys))
    spec = specs[0]
    if _active_runs(spec.dag_id):
        sys.exit(f"{spec.dag_id} has a run in progress - wait for it (make runs DAG={spec.dag_id}), then reset")

    sink_conn = replace(conn_params(spec.sink.conn_id), session_label="make:reset-table")
    endpoint = Endpoint(spec.sink.database, spec.sink.schema, spec.sink.table, options=dict(spec.sink_options))
    where = ".".join(p for p in (spec.sink.database, spec.sink.schema, spec.sink.table) if p)
    store = None
    if spec.incremental_key:
        state_conn, schema = conn_params(STATE_CONN_ID), state_schema_name()
        store = StateStore(lambda: connect(state_conn, schema=schema), schema=schema)
    watermark = store.load(state_key) if store else None

    with registry.sink_class(spec.sink.connector)(sink_conn) as sink:
        exists = sink.drop_table(endpoint, dry_run=True)
        print(f"Reset {state_key}\n"
              f"  DAG / task:  {spec.dag_id} / {spec.task_id}\n"
              f"  drop:        {spec.sink.connector} {spec.sink.conn_id}: {where} "
              f"({'exists' if exists else 'does not exist'}), and its leftover staging tables\n"
              f"  watermark:   {_watermark_text(spec.incremental_key, watermark)}")
        if not confirm:
            print("\nDry run - nothing changed. To drop the table and delete the watermark, rerun with CONFIRM=yes")
            return 0
        sink.drop_table(endpoint, dry_run=False)
    if watermark:
        store.clear(state_key)
    print(f"\nDropped {where}{' and deleted its watermark' if watermark else ''}. The next run recreates the "
          f"table from the contract and reloads everything:\n  make trigger DAG={spec.dag_id}")
    return 0


def _watermark_text(incremental_key: Optional[str], watermark) -> str:
    if not incremental_key:
        return "none (no incremental_key - every run reads everything)"
    if watermark is None:
        return f"none saved yet ({incremental_key})"
    return (f"{incremental_key} = {watermark.last_value} ({watermark.rows_synced} rows, "
            f"saved {watermark.synced_at:%Y-%m-%d %H:%M} UTC) - the reset deletes it: the next run is a full read")


def _active_runs(dag_id: str) -> List:
    from airflow.models import DagRun

    return [r for r in DagRun.find(dag_id=dag_id) if str(r.state) in ("running", "queued")]


# ── shared ─────────────────────────────────────────────────────────────────────


def _check_dag(dag_id: str, unpaused: bool = False) -> None:
    """The DAG exists - and, to trigger it, isn't paused: a paused DAG's run would wait forever"""
    from airflow.models import DagModel

    dag = DagModel.get_dagmodel(dag_id)
    if dag is None:
        sys.exit(f"No DAG {dag_id!r} - list them with: make dags")
    if unpaused and dag.is_paused:
        sys.exit(f"{dag_id} is paused - its runs would wait. Unpause it in the UI, or: airflow dags unpause {dag_id}")


def _run(dag_id: str, run_id: str):
    from airflow.models import DagRun

    found = DagRun.find(dag_id=dag_id, run_id=run_id)
    if not found:
        sys.exit(f"{dag_id} has no run {run_id!r} - list them with: make runs DAG={dag_id}")
    return found[0]


def _when(run) -> datetime:
    return run.start_date or run.queued_at or run.logical_date or run.run_after


def _duration(start: Optional[datetime], end: Optional[datetime]) -> str:
    if not start:
        return "not started"
    seconds = ((end or datetime.now(timezone.utc)) - start).total_seconds()
    text = f"{seconds:.0f}s" if seconds < 120 else f"{seconds / 60:.1f} min"
    return text if end else f"{text} so far"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%H:%M:%S")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m include.adapters.ops", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("trigger").add_argument("dag_id")
    commands.add_parser("runs").add_argument("dag_id")
    log = commands.add_parser("task-log")
    log.add_argument("dag_id")
    log.add_argument("--run")
    log.add_argument("--task")
    reset = commands.add_parser("reset-table")
    reset.add_argument("state_key")
    reset.add_argument("--confirm", action="store_true")
    args = parser.parse_args(argv)

    if args.command == "trigger":
        return trigger(args.dag_id)
    if args.command == "runs":
        return runs(args.dag_id)
    if args.command == "task-log":
        return task_log(args.dag_id, args.run, args.task)
    return reset_table(args.state_key, args.confirm)


if __name__ == "__main__":
    sys.exit(main())
