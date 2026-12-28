"""include/sync/keys.py: one row per key - per batch before the write, and a count after an upsert run."""

import pytest

from include.sync.errors import not_retryable
from include.sync.keys import DuplicateKeyError, check_batch_keys, check_synced_count


def test_unique_keys_pass():
    check_batch_keys([{"id": 1}, {"id": 2}], ["id"], "t", 1)


def test_no_key_means_no_check():
    check_batch_keys([{"id": 1}, {"id": 1}], [], "t", 1)


def test_a_repeated_key_fails_naming_the_values():
    rows = [{"code": ""}] * 8 + [{"code": "KEN"}, {"code": "TZA"}, {"code": "TZA"}]
    with pytest.raises(DuplicateKeyError, match=r"countries: 10 rows in batch 3 share a primary key \['code'\]: "
                                                r"'' ×8, 'TZA' ×2 - the key isn't unique in the source"):
        check_batch_keys(rows, ["code"], "countries", 3)


def test_a_composite_key_is_compared_whole():
    rows = [{"a": 1, "b": 1}, {"a": 1, "b": 2}, {"a": 1, "b": 2}]
    with pytest.raises(DuplicateKeyError, match=r"\(1, 2\) ×2"):
        check_batch_keys(rows, ["a", "b"], "t", 1)
    check_batch_keys(rows[:2], ["a", "b"], "t", 1)


def test_only_the_first_values_are_listed():
    rows = [{"id": i} for i in range(7)] * 2
    with pytest.raises(DuplicateKeyError, match=r"0 ×2, 1 ×2, 2 ×2, 3 ×2, 4 ×2 \(and 2 more\)"):
        check_batch_keys(rows, ["id"], "t", 1)


def test_a_null_in_the_key_fails():
    with pytest.raises(DuplicateKeyError, match=r"2 rows in batch 1 have a null in the primary key \['a', 'b'\]"):
        check_batch_keys([{"a": 1, "b": None}, {"a": None, "b": 2}, {"a": 1, "b": 2}], ["a", "b"], "t", 1)


@pytest.mark.parametrize("written, synced", [(258, 258), (258, None), (0, 0)])
def test_a_full_count_or_no_count_passes(written, synced):
    check_synced_count(written, synced, ["uuid"], "t")


def test_rows_collapsed_across_batches_fail():
    with pytest.raises(DuplicateKeyError, match=r"t: the run wrote 258 rows but only 251 carry its _sync_at - "
                                                r"7 rows were overwritten .* primary key \['alpha_3'\]"):
        check_synced_count(258, 251, ["alpha_3"], "t")


def test_duplicate_keys_are_never_retried():
    with pytest.raises(DuplicateKeyError) as e:
        check_batch_keys([{"id": 1}, {"id": 1}], ["id"], "t", 1)
    assert not_retryable(e.value)
