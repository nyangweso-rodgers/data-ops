# include/connectors/postgres/extract.py
"""PostgreSQL source: server-side (named) cursor, so large tables stream in batches."""

import uuid
from typing import Any, Iterator, List

from include.connectors.base import ReadRequest, SourceConnector, require_database
from include.connectors.postgres.client import connection, qualified, quote_ident
from include.models import Row


def build_select(request: ReadRequest) -> tuple:
    """Return (sql, params) for a ReadRequest - always execute with params (even empty) so %% unescapes"""
    ep = request.endpoint
    cols = ", ".join(quote_ident(c.name) for c in request.columns)
    relation = f"({ep.query.replace('%', '%%')}) AS q" if ep.query else qualified(ep.schema, ep.table)
    sql = f"SELECT {cols} FROM {relation}"
    params: List[Any] = []

    if request.incremental_key:
        key = quote_ident(request.incremental_key)
        if request.last_value is not None:
            sql += f" WHERE {key} {'>=' if request.inclusive else '>'} %s"
            params.append(request.last_value)
        sql += f" ORDER BY {key}"
    return sql, tuple(params)


class PostgresSource(SourceConnector):
    def read(self, request: ReadRequest) -> Iterator[List[Row]]:
        sql, params = build_select(request)
        names = [c.name for c in request.columns]
        # Read-only: closing ends the transaction (a rollback) - even when the read fails
        with connection(self.conn, require_database(request.endpoint, "Postgres", "source"),
                        request.endpoint.schema) as conn:
            # Named cursor = server-side; must live inside a transaction
            with conn.cursor(name=f"dataflow_{uuid.uuid4().hex[:12]}") as cur:
                cur.itersize = request.batch_size
                cur.execute(sql, params)
                while True:
                    rows = cur.fetchmany(request.batch_size)
                    if not rows:
                        break
                    yield [dict(zip(names, row)) for row in rows]
