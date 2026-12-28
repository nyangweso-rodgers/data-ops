# include/connectors/clickhouse/extract.py
"""ClickHouse source: streams row blocks over HTTP and re-batches them to batch_size."""

from typing import Any, Dict, Iterator, List, Optional, Tuple

from include.connectors.base import ReadRequest, SourceConnector, require_database
from include.connectors.clickhouse.client import connect, qualified, quote_ident
from include.models import Row


def build_select(request: ReadRequest) -> Tuple[str, Optional[Dict[str, Any]]]:
    """
    Return (sql, parameters). clickhouse-connect only %-formats a query when it gets
    parameters, so a custom query's literal % is escaped only in that case.
    """
    ep = request.endpoint
    cols = ", ".join(quote_ident(c.name) for c in request.columns)
    has_params = bool(request.incremental_key and request.last_value is not None)

    if ep.query:
        query = ep.query.replace("%", "%%") if has_params else ep.query
        relation = f"({query}) AS q"
    else:
        relation = qualified(ep.database, ep.table)
    sql = f"SELECT {cols} FROM {relation}"

    if not request.incremental_key:
        return sql, None
    key = quote_ident(request.incremental_key)
    if has_params:
        sql += f" WHERE {key} {'>=' if request.inclusive else '>'} %(last_value)s"
    sql += f" ORDER BY {key}"
    return sql, ({"last_value": request.last_value} if has_params else None)


class ClickHouseSource(SourceConnector):
    def read(self, request: ReadRequest) -> Iterator[List[Row]]:
        sql, parameters = build_select(request)
        names = [c.name for c in request.columns]
        client = connect(self.conn, require_database(request.endpoint, "ClickHouse", "source"))
        try:
            batch: List[Row] = []
            with client.query_row_block_stream(sql, parameters=parameters) as stream:
                for block in stream:
                    for row in block:
                        batch.append(dict(zip(names, row, strict=True)))
                        if len(batch) >= request.batch_size:
                            yield batch
                            batch = []
            if batch:
                yield batch
        finally:
            client.close()
