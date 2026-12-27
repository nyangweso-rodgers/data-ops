# include/maintenance/logs.py
"""
Keeps the Airflow logs folder bounded - by age AND by total size.

    1. Delete files older than retention_days
    2. If the folder is still over max_bytes, delete the oldest files until it is
       at or below target_ratio × max_bytes (trimming below the cap means it isn't
       re-triggered on every run)
    3. Never touch files modified in the last min_age_minutes (actively written logs)
    4. Remove empty directories

Plain Python (no Airflow imports) so it is unit-testable; used by dags/maintenance/cleanup_airflow_logs.py.
"""

import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)

MB = 1024 * 1024


@dataclass
class CleanupResult:
    files_before: int
    bytes_before: int
    deleted_by_age: int
    deleted_by_size: int
    bytes_freed: int
    bytes_after: int

    def summary(self) -> str:
        return (
            f"{self.files_before} files / {self.bytes_before / MB:.1f} MB before; "
            f"deleted {self.deleted_by_age} by age + {self.deleted_by_size} by size "
            f"({self.bytes_freed / MB:.1f} MB freed); {self.bytes_after / MB:.1f} MB after"
        )


def cleanup_logs(
    root: Path,
    max_bytes: int,
    retention_days: float,
    target_ratio: float = 0.8,
    min_age_minutes: float = 30,
    now: Optional[float] = None,
) -> CleanupResult:
    root = Path(root)
    if not root.is_dir():
        raise FileNotFoundError(f"Log directory does not exist: {root}")
    if not 0 < target_ratio <= 1:
        raise ValueError("target_ratio must be in (0, 1]")

    now = time.time() if now is None else now
    age_cutoff = now - retention_days * 86400
    active_cutoff = now - min_age_minutes * 60

    files = _scan(root)  # [(mtime, size, path)] oldest first
    files_before, bytes_before = len(files), sum(size for _, size, _ in files)
    total = bytes_before
    freed = deleted_by_age = deleted_by_size = 0
    kept: List[Tuple[float, int, Path]] = []

    for mtime, size, path in files:
        if mtime < age_cutoff and mtime < active_cutoff and _delete(path):
            deleted_by_age += 1
            freed += size
            total -= size
        else:
            kept.append((mtime, size, path))

    if total > max_bytes:
        target = max_bytes * target_ratio
        for mtime, size, path in kept:  # Still oldest first
            if total <= target:
                break
            if mtime < active_cutoff and _delete(path):
                deleted_by_size += 1
                freed += size
                total -= size
        if total > max_bytes:
            logger.warning(
                "Logs still %.1f MB (> cap %.1f MB) - the rest was written in the last %s minutes",
                total / MB, max_bytes / MB, min_age_minutes,
            )

    _remove_empty_dirs(root)
    result = CleanupResult(files_before, bytes_before, deleted_by_age, deleted_by_size, freed, total)
    logger.info("Log cleanup: %s", result.summary())
    return result


def _scan(root: Path) -> List[Tuple[float, int, Path]]:
    files = []
    for dirpath, _, filenames in os.walk(root):
        for name in filenames:
            path = Path(dirpath) / name
            try:
                st = path.stat()
            except OSError:  # Deleted/rotated while scanning
                continue
            files.append((st.st_mtime, st.st_size, path))
    files.sort(key=lambda f: f[0])
    return files


def _delete(path: Path) -> bool:
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError as e:
        logger.warning("Could not delete %s: %s", path, e)
        return False


def _remove_empty_dirs(root: Path) -> None:
    for dirpath, _, _ in sorted(os.walk(root), key=lambda w: len(w[0]), reverse=True):
        path = Path(dirpath)
        if path != root:
            try:
                path.rmdir()  # Only succeeds when empty
            except OSError:
                pass
