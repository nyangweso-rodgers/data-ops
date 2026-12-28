# include/connectors/mysql/extract.py
"""MySQL source: streams batches through a server-side cursor instead of loading the table into memory."""

from typing import Any, Iterator, List

from include.connectors.base import ReadRequest, SourceConnector, require_database
from include.connectors.mysql.client import connection, quote_ident
from include.mappers.type_mapper import is_mysql_flag
from include.models import Row


def as_flag(value: Any) -> Any:
    """tinyint(1) arrives as 0/1, bit(1) as b'\\x00'/b'\\x01' - the mapper gave both a boolean column"""
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        return int.from_bytes(value, "big") != 0
    return bool(value)


def build_select(request: ReadRequest) -> tuple:
    """Return (sql, params) for a ReadRequest - always execute with params (even empty) so %% unescapes"""
    ep = request.endpoint
    cols = ", ".join(quote_ident(c.name) for c in request.columns)
    if ep.query:
        relation = f"({ep.query.replace('%', '%%')}) AS q"
    elif ep.database:
        relation = f"{quote_ident(ep.database)}.{quote_ident(ep.table)}"
    else:
        relation = quote_ident(ep.table)
    sql = f"SELECT {cols} FROM {relation}"
    params: List[Any] = []

    if request.incremental_key:
        key = quote_ident(request.incremental_key)
        if request.last_value is not None:
            sql += f" WHERE {key} {'>=' if request.inclusive else '>'} %s"
            params.append(request.last_value)
        sql += f" ORDER BY {key}"
    return sql, tuple(params)


class MySQLSource(SourceConnector):
    def read(self, request: ReadRequest) -> Iterator[List[Row]]:
        sql, params = build_select(request)
        names = [c.name for c in request.columns]
        flags = [c.name for c in request.columns if c.type and is_mysql_flag(c.type)]
        with connection(self.conn, require_database(request.endpoint, "MySQL", "source"), streaming=True) as db:
            cur = db.cursor()
            try:
                cur.execute(sql, params)
                while True:
                    rows = cur.fetchmany(request.batch_size)
                    if not rows:
                        break
                    batch = [dict(zip(names, row)) for row in rows]
                    for row in batch:
                        for name in flags:
                            row[name] = as_flag(row[name])
                    yield batch
            finally:
                cur.close()  # SSCursor must be drained/closed before the connection
