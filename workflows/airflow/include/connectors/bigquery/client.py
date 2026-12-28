# include/connectors/bigquery/client.py
"""
BigQuery connectivity (google-cloud-bigquery) and identifier quoting.

Connection: an Airflow google_cloud_platform connection. extra (plain or
extra__google_cloud_platform__-prefixed keys): project, keyfile_dict (JSON
string or mapping) or key_path, location. Without a key, Application Default
Credentials are used (e.g. workload identity).

Naming (dbt's convention): endpoint database = GCP project (defaults to the
connection's project), schema = dataset, table = table.

Same function names as the other database clients - BigQuery's schema is a dataset:
    create_schema(client, project, dataset)   the dataset, if it doesn't exist (in the client's location)
"""

import json
from typing import Any, Optional

from include.connectors.base import ConnectorValidationError, ConnParams

GCP_PREFIX = "extra__google_cloud_platform__"
SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]


def option(conn: ConnParams, key: str) -> Any:
    return conn.extra.get(key) or conn.extra.get(f"{GCP_PREFIX}{key}")


def connect(conn: ConnParams, project: Optional[str] = None):
    from google.cloud import bigquery  # Lazy: only tasks that use BigQuery need the driver
    from google.oauth2 import service_account

    keyfile = option(conn, "keyfile_dict")
    key_path = option(conn, "key_path")
    if keyfile:
        info = json.loads(keyfile) if isinstance(keyfile, str) else dict(keyfile)
        credentials = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
    elif key_path:
        credentials = service_account.Credentials.from_service_account_file(key_path, scopes=SCOPES)
    else:
        credentials = None  # Application Default Credentials

    project = project or option(conn, "project") or getattr(credentials, "project_id", None)
    return bigquery.Client(project=project, credentials=credentials, location=option(conn, "location"))


def create_schema(client, project: str, dataset: str) -> bool:
    """
    Create the dataset if it's missing - True if it was created, in the connection's location.
    Checked first: creating with exists_ok still needs bigquery.datasets.create when it exists.
    """
    from google.api_core.exceptions import NotFound
    from google.cloud import bigquery

    dataset_id = f"{project}.{dataset}"
    try:
        client.get_dataset(dataset_id)
        return False
    except NotFound:
        pass
    new = bigquery.Dataset(dataset_id)
    new.location = client.location
    client.create_dataset(new, exists_ok=True)  # exists_ok: a racing task
    return True


def quote_ident(name: str) -> str:
    return "`" + name.replace("\\", "\\\\").replace("`", "\\`") + "`"


def table_ref(project: Optional[str], dataset: Optional[str], table: str) -> str:
    """`project.dataset.table` as one quoted path - BigQuery's preferred form"""
    if not dataset:
        raise ConnectorValidationError(f"BigQuery: table '{table}' needs a dataset - set `schema` on the source/sink")
    parts = [p for p in (project, dataset, table) if p]
    for p in parts:
        if "`" in p:
            raise ConnectorValidationError(f"BigQuery: invalid name {p!r}")
    return "`" + ".".join(parts) + "`"


def table_id(project: str, dataset: str, table: str) -> str:
    """project.dataset.table, unquoted - for the client API (get_table, load jobs)"""
    return f"{project}.{dataset}.{table}"
