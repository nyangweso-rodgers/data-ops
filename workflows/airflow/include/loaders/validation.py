# include/loaders/validation.py
"""
Checks shared by the config and schema loaders - no knowledge of pipelines or contracts.
Callers pass their own error class, so failures keep their domain type
(PipelineConfigError, SchemaError ...).
"""

from pathlib import Path
from typing import Any, Dict, Iterable, Type

import yaml


class _UniqueKeyLoader(yaml.SafeLoader):
    """
    safe_load, but a key repeated in one mapping is an error - plain YAML keeps the last
    value silently (a second block, column or write_mode would quietly win).
    """

    def construct_mapping(self, node, deep=False):
        first_line: Dict[Any, int] = {}
        for key_node, _ in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":  # <<: *anchor overrides on purpose
                continue
            key = self.construct_object(key_node, deep=deep)
            try:
                if key in first_line:
                    raise yaml.constructor.ConstructorError(
                        None, None, f"duplicate key {key!r} (first on line {first_line[key]})", key_node.start_mark
                    )
                first_line[key] = key_node.start_mark.line + 1
            except TypeError:  # Unhashable key - the base class reports it
                pass
        return super().construct_mapping(node, deep=deep)


def read_yaml(path: Path, error: Type[Exception] = ValueError) -> Dict[str, Any]:
    """A YAML file whose top level is a mapping, with no repeated keys; an empty file is {}"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.load(f, Loader=_UniqueKeyLoader) or {}  # noqa: S506 - a SafeLoader subclass
    except (OSError, yaml.YAMLError) as e:
        raise error(f"{path}: could not read YAML - {e}") from e

    if not isinstance(data, dict):
        raise error(f"{path}: top level must be a mapping")
    return data


def check_keys(
    data: Any,
    required: Iterable[str],
    allowed: Iterable[str],
    where: str,
    error: Type[Exception] = ValueError,
) -> None:
    """data must be a mapping with every required key and nothing outside allowed"""
    if not isinstance(data, dict):
        raise error(f"{where}: must be a mapping")
    required, allowed = set(required), set(allowed)  # Once - a generator would be empty the second time
    missing = required - data.keys()
    unknown = data.keys() - allowed
    if missing:
        raise error(f"{where}: missing required keys {sorted(missing)}")
    if unknown:
        raise error(f"{where}: unknown keys {sorted(unknown)}. Allowed: {sorted(allowed)}")
