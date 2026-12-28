"""include/adapters/ops.py: the parts of the Make targets that don't need a running Airflow."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from include.adapters import ops

T0 = datetime(2026, 12, 28, 9, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("end, text", [(T0 + timedelta(seconds=42), "42s"), (T0 + timedelta(minutes=5), "5.0 min")])
def test_duration(end, text):
    assert ops._duration(T0, end) == text


def test_duration_of_a_run_in_progress_or_not_started():
    assert ops._duration(datetime.now(timezone.utc) - timedelta(seconds=3), None).endswith("s so far")
    assert ops._duration(None, None) == "not started"


def test_watermark_text_says_what_the_reset_deletes():
    saved = SimpleNamespace(last_value="2026-12-28 09:16:06+00:00", rows_synced=258, synced_at=T0)
    assert ops._watermark_text("last_updated_timestamp", saved) == (
        "last_updated_timestamp = 2026-12-28 09:16:06+00:00 (258 rows, saved 2026-12-28 09:00 UTC) - the reset "
        "deletes it: the next run is a full read")
    assert ops._watermark_text("updated_at", None) == "none saved yet (updated_at)"
    assert ops._watermark_text(None, None).startswith("none (no incremental_key")


def test_latest_attempt_sorts_numerically(tmp_path):
    paths = [tmp_path / f"attempt={n}.log" for n in (1, 10, 2)]
    assert max(paths, key=ops._attempt_number).name == "attempt=10.log"


def test_reset_is_a_dry_run_unless_confirmed(monkeypatch):
    calls = []
    monkeypatch.setattr(ops, "reset_table", lambda key, confirm: calls.append((key, confirm)) or 0)
    ops.main(["reset-table", "k"])
    ops.main(["reset-table", "k", "--confirm"])
    assert calls == [("k", False), ("k", True)]
