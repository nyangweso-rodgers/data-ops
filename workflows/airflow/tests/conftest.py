"""
Shared test helpers. Run from workflows/airflow: `pytest` (pyproject sets pythonpath and testpaths).

    tests/unit/<domain>/   mirrors include/<domain>/ - pure Python, no Airflow, no live systems
    tests/dags/            needs Airflow installed (skipped otherwise) - run in the Airflow image
"""

import itertools
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

META = {"version": "1.0", "created": "2026-01-01", "owner": "data-eng", "description": "test contract"}

_names = itertools.count()


@pytest.fixture
def write_contract(tmp_path):
    """
    write_contract({"id": {"type": "int"}}, primary_key=["id"]) → path of a valid contract.
    Every call writes a new file: loaded contracts are cached by path.
    """
    def write(columns: Dict[str, Any], type: str = "mysql", primary_key: Optional[List[str]] = None,
              endpoint: Optional[str] = None, meta: Any = META, **source_extra) -> Path:
        source = {"type": type, "columns": columns, **source_extra}
        if primary_key is not None:
            source["primary_key"] = primary_key
        if endpoint is not None:
            source["endpoint"] = endpoint
        path = tmp_path / f"contract_{next(_names)}.yml"
        path.write_text(yaml.safe_dump({"_meta": meta, "source": source}, sort_keys=False))
        return path
    return write


@pytest.fixture
def write_raw(tmp_path):
    """write_raw("text") → path of a YAML file with exactly that text (malformed cases)"""
    def write(text: str) -> Path:
        path = tmp_path / f"raw_{next(_names)}.yml"
        path.write_text(text)
        return path
    return write
