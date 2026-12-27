"""include/loaders/validation.py: YAML reading (no repeated keys) and key checks shared by both loaders."""

import pytest

from include.loaders.validation import check_keys, read_yaml


@pytest.mark.parametrize("text, message", [
    ("a: 1\nb: 2\na: 3\n", r"duplicate key 'a' \(first on line 1\)"),
    ("block:\n  tables:\n    - name: t\n      mode: x\n      mode: y\n", r"duplicate key 'mode' \(first on line 4\)"),
    ("[1, 2]\n", "top level must be a mapping"),
    ("a: [unclosed\n", "could not read YAML"),
])
def test_read_yaml_rejects(write_raw, text, message):
    with pytest.raises(ValueError, match=message):
        read_yaml(write_raw(text))


def test_read_yaml_accepts_same_key_in_different_mappings_and_empty_files(write_raw):
    assert read_yaml(write_raw("a: {x: 1}\nb: {x: 2}\n")) == {"a": {"x": 1}, "b": {"x": 2}}
    assert read_yaml(write_raw("")) == {}


def test_read_yaml_allows_merge_keys(write_raw):
    data = read_yaml(write_raw("_base: &base {x: 1, y: 1}\nt:\n  <<: *base\n  y: 2\n"))
    assert data["t"] == {"x": 1, "y": 2}


def test_read_yaml_raises_the_callers_error(write_raw):
    class DomainError(ValueError):
        pass

    with pytest.raises(DomainError):
        read_yaml(write_raw("a: 1\na: 2\n"), DomainError)


def test_check_keys():
    check_keys({"a": 1}, ["a"], ["a", "b"], "w")
    with pytest.raises(ValueError, match=r"w: missing required keys \['a'\]"):
        check_keys({}, ["a"], ["a"], "w")
    with pytest.raises(ValueError, match=r"unknown keys \['x'\]. Allowed: \['a', 'b'\]"):
        check_keys({"x": 1}, [], (k for k in ["a", "b"]), "w")  # A generator still lists what's allowed
    with pytest.raises(ValueError, match="w: must be a mapping"):
        check_keys([], [], [], "w")
