# include/sync/keys.py
"""
Key checks around the writes - a table keyed by primary_key must get one row per key:

    check_batch_keys     before each write: no key value twice in a batch, no null in a key.
                         Postgres would refuse the batch ("ON CONFLICT DO UPDATE command cannot
                         affect row a second time") without naming the key; MySQL and ClickHouse
                         would keep one row and drop the others silently.
    check_synced_count   after an upsert run: the rows carrying this run's _sync_at must be as
                         many as the run wrote. Fewer means rows collapsed into one another - a key
                         repeated across batches, which no single batch shows. Costs one count
                         query; no keys are kept in memory, so runs still stream.

Both raise DuplicateKeyError (a data or config problem: never retried). Nothing is ever
de-duplicated here - the fix is a key that is unique in the source (primary_key in the
pipeline config).
"""

from collections import Counter
from typing import List, Optional

from include.models import Row

SHOWN = 5  # Key values listed in a message


class DuplicateKeyError(ValueError):
    """Rows of one run share a primary_key value, or have a null in it"""


def check_batch_keys(rows: List[Row], key: List[str], where: str, batch: int) -> None:
    """Fail when a batch repeats a key value or has a null in a key column - names the values"""
    if not key:
        return
    values = [tuple(row.get(k) for k in key) for row in rows]
    nulls = sum(1 for v in values if any(part is None for part in v))
    if nulls:
        raise DuplicateKeyError(
            f"{where}: {nulls} rows in batch {batch} have a null in the primary key {key} - "
            "every key column must be set; pick a key the source always fills (primary_key in the pipeline config)")
    repeated = [(v, n) for v, n in Counter(values).most_common() if n > 1]
    if repeated:
        shown = ", ".join(f"{_key_text(v)} ×{n}" for v, n in repeated[:SHOWN])
        more = f" (and {len(repeated) - SHOWN} more)" if len(repeated) > SHOWN else ""
        raise DuplicateKeyError(
            f"{where}: {sum(n for _, n in repeated)} rows in batch {batch} share a primary key {key}: "
            f"{shown}{more} - the key isn't unique in the source; pick one that is "
            "(primary_key in the pipeline config)")


def check_synced_count(written: int, synced: Optional[int], key: List[str], where: str) -> None:
    """Fail when fewer rows carry the run's _sync_at than it wrote - rows collapsed across batches"""
    if synced is None or synced >= written:
        return
    raise DuplicateKeyError(
        f"{where}: the run wrote {written} rows but only {synced} carry its _sync_at - {written - synced} rows "
        f"were overwritten by later rows of the same run with the same primary key {key}. The key isn't unique "
        "in the source; pick one that is (primary_key in the pipeline config). If the source sent rows older "
        "than the stored ones, the version check kept the stored rows instead - that also shows here.")


def _key_text(value: tuple) -> str:
    return repr(value[0]) if len(value) == 1 else repr(value)


__all__ = ["DuplicateKeyError", "check_batch_keys", "check_synced_count"]
