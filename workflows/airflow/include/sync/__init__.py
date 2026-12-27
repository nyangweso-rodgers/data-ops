# include/sync/__init__.py
"""
Syncs one table from source to sink - orchestrator-agnostic:

    runner.py  run(spec, get_conn, state_store) → RunResult - one TableSpec end to end
    state.py   StateStore - the incremental watermark per state_key (dataflow_sync_state)

    from include import sync
    result = sync.run(spec, get_conn=..., state_store=sync.StateStore(connect, schema))
"""

from include.sync.runner import RunResult, run, to_target_rows
from include.sync.state import StateStore

__all__ = ["RunResult", "StateStore", "run", "to_target_rows"]
