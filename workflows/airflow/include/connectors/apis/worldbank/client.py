# include/connectors/apis/worldbank/client.py
"""
World Bank Indicators API v2 HTTP client (https://datahelpdesk.worldbank.org/knowledgebase/topics/125589).
Public, no key.

Connection (HTTP): host = https://api.worldbank.org. No login, no password.

Every response is JSON when `format=json` is sent. A page is a two-element list
    [{"page", "pages", "per_page", "total", "lastupdated", ...}, [records...]]
and paging is page/per_page, starting at page 1. A page past the data (or a query with
no data, e.g. a year not published yet) is [{"pages": 0, ...}, null].
An invalid request still answers 200, with a one-element list instead:
    [{"message": [{"id": "120", "key": "Invalid value", "value": "..."}]}]
which is raised here as a ConnectorValidationError - a config problem, never retried.
The config's batch_size is sent as per_page, as set.
"""

from typing import Any, Dict, Iterator, List, Tuple

from include.connectors.apis.client import ApiClient
from include.connectors.base import ConnectorValidationError

COUNTRIES_PATH = "/v2/country"
# The catalogue: the lists the data is described by - each read whole, no options
INDICATORS_PATH = "/v2/indicator"
SOURCES_PATH = "/v2/source"
TOPICS_PATH = "/v2/topic"
REGIONS_PATH = "/v2/region"
INCOME_LEVELS_PATH = "/v2/incomelevel"
LENDING_TYPES_PATH = "/v2/lendingtype"
INDICATOR_VALUES_PATH = "/v2/country/all/indicator/{indicator}"  # one indicator per request, every country


class WorldBankClient(ApiClient):
    def pages(self, path: str, page_size: int,
              params: Dict[str, Any]) -> Iterator[Tuple[Dict[str, Any], List[Dict[str, Any]]]]:
        """(page header, records) for each non-empty page of a paged endpoint, page 1 to the last"""
        page = 1
        while True:
            data = self.get(path, {**params, "format": "json", "per_page": page_size, "page": page})
            meta, records = _unpack(path, data)
            if records:
                yield meta, records
            if not records or page >= int(meta.get("pages") or 0):
                break
            page += 1


def _unpack(path: str, data: Any):
    if isinstance(data, list) and len(data) == 1 and isinstance(data[0], dict) and "message" in data[0]:
        messages = "; ".join(f"{m.get('key')}: {m.get('value')}" for m in data[0]["message"] or [])
        raise ConnectorValidationError(f"World Bank {path}: the API refused the request - {messages}")
    if not (isinstance(data, list) and len(data) == 2 and isinstance(data[0], dict)
            and (data[1] is None or isinstance(data[1], list))):
        raise ConnectorValidationError(
            f"World Bank {path}: expected [meta, [records]], got {type(data).__name__}")
    return data[0], data[1] or []
