# include/connectors/apis/extract.py
"""
Base source for API connectors: turns raw JSON records into rows keyed by
source column name using each column's source_path (e.g. fields.status.name).

Subclasses set client_class and STREAMS, and implement fetch(), yielding batches
of RAW records. STREAMS maps each stream (the config's table `name`) to the HTTP
path it reads; the contract's source.endpoint must name the same path, so a
contract can't be pointed at the wrong stream.
"""

from abc import abstractmethod
from typing import Any, Dict, Iterator, List, Type

from include.connectors.apis.client import ApiClient
from include.connectors.base import ConnectorError, ConnParams, ReadRequest, Row, SourceConnector
from include.connectors.records import extract_row

__all__ = ["ApiSource", "extract_row"]


class ApiSource(SourceConnector):
    client_class: Type[ApiClient] = ApiClient
    STREAMS: Dict[str, str] = {}  # stream → HTTP path, as written in the contracts' source.endpoint

    def __init__(self, conn: ConnParams):
        super().__init__(conn)
        self.client = self.client_class(conn)

    def read(self, request: ReadRequest) -> Iterator[List[Row]]:
        self.check_stream(request)
        for raw_batch in self.fetch(request):
            if raw_batch:
                yield [extract_row(raw, request.columns) for raw in raw_batch]

    def check_stream(self, request: ReadRequest) -> None:
        name = type(self).__name__
        stream = request.endpoint.table
        if stream not in self.STREAMS:
            raise ConnectorError(f"{name}: unknown stream '{stream}'. Available: {sorted(self.STREAMS)}")
        if request.api_endpoint != self.STREAMS[stream]:
            raise ConnectorError(
                f"{name} stream '{stream}' reads {self.STREAMS[stream]}, but its contract's source.endpoint is "
                f"{request.api_endpoint!r} - wrong schema_path, or the contract describes another endpoint"
            )

    @abstractmethod
    def fetch(self, request: ReadRequest) -> Iterator[List[Dict[str, Any]]]:
        """Yield batches of raw API records (the stream is already checked)"""

    def close(self) -> None:
        self.client.close()
