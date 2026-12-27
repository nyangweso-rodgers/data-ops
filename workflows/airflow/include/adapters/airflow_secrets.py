# include/adapters/airflow_secrets.py
"""
Serves the connection registry (include/configs/_shared/connections.yml) to Airflow.

    AIRFLOW__SECRETS__BACKEND: include.adapters.airflow_secrets.RegistrySecretsBackend

Airflow asks this backend first, then AIRFLOW_CONN_* env vars, then its metadata DB.
A conn_id the registry doesn't hold returns None, so the next source is tried.
A registered connection whose ${VAR}s aren't set raises, naming the variables.
Airflow logs that error and also moves on to the next source.

Airflow builds this class itself, at startup, through the setting above.
Lookups happen when a task asks for a connection, never while DAG files are parsed.
"""

import json
import os
from pathlib import Path
from typing import Optional

try:  # Airflow 2.x
    from airflow.secrets import BaseSecretsBackend
except ImportError:  # pragma: no cover - Airflow 3
    from airflow.secrets.base_secrets import BaseSecretsBackend

from include.loaders import connections


class RegistrySecretsBackend(BaseSecretsBackend):
    def __init__(self, connections_file: Optional[str] = None, **kwargs):
        super().__init__(**kwargs)
        self.connections_file = Path(connections_file) if connections_file else None

    def get_conn_value(self, conn_id: str) -> Optional[str]:
        specs = connections.load_connections(self.connections_file)  # Re-read: edits apply without a restart
        spec = specs.get(conn_id)
        if spec is None:
            return None
        return json.dumps(connections.resolve(spec, os.environ))

    def get_variable(self, key: str) -> Optional[str]:
        return None  # Connections only - Variables keep their usual sources
