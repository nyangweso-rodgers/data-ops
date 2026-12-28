# include/connectors/apis/restcountries/client.py
"""
REST Countries v5 HTTP client (https://restcountries.com/docs/countries) - a public API
with a free API key, used as a second end-to-end test pipeline.

Connection (HTTP): host = https://api.restcountries.com, password = the API key (sent as
`Authorization: Bearer <key>`; sign up at https://restcountries.com/sign-up). No login.

Paging: limit/offset. Every page is an envelope
    {"data": {"objects": [...], "meta": {"total", "count", "limit", "offset", "more"}}}
and `more` says whether records lie past this page. Results are sorted by names.common.
The free plan takes limit 1-100 - the config's batch_size is sent as set, never capped here.
"""

from typing import Any, Dict, Iterator, List, Optional

from include.connectors.apis.client import ApiClient
from include.connectors.base import ConnectorValidationError, ConnParams

COUNTRIES_PATH = "/countries/v5"


class RestCountriesClient(ApiClient):
    def __init__(self, conn: ConnParams):
        super().__init__(conn)
        if not conn.password:
            raise ConnectorValidationError(
                "REST Countries: the connection needs password = the API key (RESTCOUNTRIES_API_KEY)")

    def countries(self, page_size: int, fields: Optional[List[str]] = None) -> Iterator[List[Dict[str, Any]]]:
        """Pages of country objects; `fields` (dot paths) = response_fields, only what the contract reads"""
        params: Dict[str, Any] = {"limit": page_size, "offset": 0}
        if fields:
            params["response_fields"] = ",".join(fields)
        while True:
            data = self.get(COUNTRIES_PATH, params)
            body = data.get("data") if isinstance(data, dict) else None
            if not isinstance(body, dict) or not isinstance(body.get("objects"), list):
                raise ConnectorValidationError(
                    f"REST Countries {COUNTRIES_PATH}: expected {{data: {{objects: [...]}}}}, "
                    f"got {type(data).__name__}")
            objects = body["objects"]
            if objects:
                yield objects
            if not objects or not (body.get("meta") or {}).get("more"):
                break
            params["offset"] += len(objects)

    @property
    def session(self):
        session = super().session
        session.auth = None  # Bearer token, not the basic auth ApiClient sets from login/password
        session.headers["Authorization"] = f"Bearer {self.conn.password}"
        return session
