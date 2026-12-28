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
from include.connectors.base import ConnectorValidationError, ConnParams, ReadRequest, SourceConnector
from include.models import Row, SourceColumn
from include.parsers import parse

__all__ = ["ApiSource", "extract_json"]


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
                yield [extract_json(raw, request.columns) for raw in raw_batch]

    def check_stream(self, request: ReadRequest) -> None:
        name = type(self).__name__
        stream = request.endpoint.table
        if stream not in self.STREAMS:
            raise ConnectorValidationError(f"{name}: unknown stream '{stream}'. Available: {sorted(self.STREAMS)}")
        if request.api_endpoint != self.STREAMS[stream]:
            raise ConnectorValidationError(
                f"{name} stream '{stream}' reads {self.STREAMS[stream]}, but its contract's source.endpoint is "
                f"{request.api_endpoint!r} - wrong schema_path, or the contract describes another endpoint"
            )

    @abstractmethod
    def fetch(self, request: ReadRequest) -> Iterator[List[Dict[str, Any]]]:
        """Yield batches of raw API records (the stream is already checked)"""

    def close(self) -> None:
        self.client.close()


def extract_json(raw: Dict[str, Any], columns: List[SourceColumn]) -> Row:
    """One raw API record → a row keyed by source column name: each column's source_path, parsed as its type"""
    return {col.name: parse(col.type, _dig(raw, col.source_path or col.name)) for col in columns}


def _dig(record: Any, path: str) -> Any:
    """Follow a dotted path (fields.status.name); None if any step is missing"""
    value = record
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value
