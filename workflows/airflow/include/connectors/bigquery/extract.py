# include/connectors/bigquery/extract.py
"""
BigQuery source: one query job, results paged by the client (page_size = batch_size).

No ORDER BY on incremental reads - sorting a large result is expensive in BigQuery
and can exceed resources, and the runner only needs the max value, which it
computes itself; the watermark is saved only after the whole run succeeds.
"""

from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, Iterator, List, Optional, Tuple

from include.connectors.base import ConnectorValidationError, ReadRequest, SourceConnector
from include.connectors.bigquery.client import connect, quote_ident, table_ref
from include.models import Row


def build_select(request: ReadRequest, project: Optional[str]) -> Tuple[str, Optional[Any]]:
    """Return (sql, last_value or None) - the value is bound as the @last_value query parameter"""
    ep = request.endpoint
    cols = ", ".join(quote_ident(c.name) for c in request.columns)
    relation = f"({ep.query}) AS q" if ep.query else table_ref(project, ep.schema, ep.table)
    sql = f"SELECT {cols} FROM {relation}"
    if request.incremental_key and request.last_value is not None:
        sql += f" WHERE {quote_ident(request.incremental_key)} {'>=' if request.inclusive else '>'} @last_value"
        return sql, request.last_value
    return sql, None


def param_type(value: Any) -> str:
    """BigQuery type for a watermark value (bool before int - bool is an int subclass)"""
    if isinstance(value, bool):
        return "BOOL"
    if isinstance(value, int):
        return "INT64"
    if isinstance(value, float):
        return "FLOAT64"
    if isinstance(value, Decimal):
        return "BIGNUMERIC"
    if isinstance(value, datetime):
        return "TIMESTAMP" if value.tzinfo else "DATETIME"
    if isinstance(value, date):
        return "DATE"
    if isinstance(value, time):
        return "TIME"
    if isinstance(value, str):
        return "STRING"
    raise ConnectorValidationError(f"BigQuery: unsupported watermark type {type(value).__name__}")


class BigQuerySource(SourceConnector):
    def read(self, request: ReadRequest) -> Iterator[List[Row]]:
        from google.cloud import bigquery

        client = connect(self.conn, request.endpoint.database)
        try:
            sql, last_value = build_select(request, request.endpoint.database or client.project)
            params = [] if last_value is None else [
                bigquery.ScalarQueryParameter("last_value", param_type(last_value), last_value)
            ]
            job = client.query(sql, job_config=bigquery.QueryJobConfig(query_parameters=params))
            names = [c.name for c in request.columns]
            for page in job.result(page_size=request.batch_size).pages:
                rows = [dict(zip(names, row.values(), strict=True)) for row in page]
                if rows:
                    yield rows
        finally:
            client.close()
