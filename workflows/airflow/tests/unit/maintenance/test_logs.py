"""include/maintenance/logs.py: age first, then oldest-first by size, never touching active files."""

import os
from pathlib import Path

import pytest

from include.maintenance import logs

NOW = 1_800_000_000.0
DAY, MINUTE = 86400, 60


def _file(root: Path, rel: str, size: int, age_seconds: float) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    os.utime(path, (NOW - age_seconds, NOW - age_seconds))
    return path


def test_deletes_by_age_and_removes_empty_dirs(tmp_path):
    old = _file(tmp_path, "scheduler/2025-07-22/a.log", 10, 30 * DAY)
    new = _file(tmp_path, "scheduler/2026-10-15/b.log", 10, 1 * DAY)

    result = logs.cleanup_logs(tmp_path, max_bytes=10_000, retention_days=14, now=NOW)

    assert not old.exists() and new.exists()
    assert not (tmp_path / "scheduler/2025-07-22").exists()
    assert (result.deleted_by_age, result.deleted_by_size, result.bytes_after) == (1, 0, 10)


def test_size_cap_deletes_oldest_first_down_to_target(tmp_path):
    files = [_file(tmp_path, f"dag_id=x/run_{i}.log", 100, (10 - i) * DAY) for i in range(10)]  # 1000 bytes

    result = logs.cleanup_logs(tmp_path, max_bytes=500, retention_days=365, target_ratio=0.8, now=NOW)

    # 1000 > 500 cap -> trim to <= 400: the 6 oldest go, the 4 newest stay
    assert [f.exists() for f in files] == [False] * 6 + [True] * 4
    assert result.deleted_by_size == 6 and result.bytes_after == 400


def test_active_files_are_never_deleted(tmp_path):
    active = _file(tmp_path, "dag_processor_manager/dag_processor_manager.log", 1000, 5 * MINUTE)
    old = _file(tmp_path, "scheduler/old.log", 100, 2 * DAY)

    result = logs.cleanup_logs(tmp_path, max_bytes=500, retention_days=365, now=NOW)

    assert active.exists() and not old.exists()
    assert result.bytes_after == 1000  # Still over cap, but only active data remains (warned)


def test_under_cap_and_young_deletes_nothing(tmp_path):
    keep = _file(tmp_path, "a.log", 100, 1 * DAY)
    result = logs.cleanup_logs(tmp_path, max_bytes=1000, retention_days=14, now=NOW)
    assert keep.exists() and result.bytes_freed == 0


def test_missing_dir_fails_loudly(tmp_path):
    with pytest.raises(FileNotFoundError):
        logs.cleanup_logs(tmp_path / "nope", max_bytes=1, retention_days=1)
