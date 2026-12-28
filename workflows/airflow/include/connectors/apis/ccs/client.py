# include/connectors/apis/ccs/client.py
"""
CCS (Call Center Studio) HTTP client: OAuth-style client credentials and cursor paging.

Connection (HTTP): host = https://api.callcenterstudio.com, login = client id,
password = client secret, extra = {"tenant": "<tenant>"}.

A token is requested from /application/access_token/ and lasts about an hour; it is
refreshed once when the API answers 401 (a long backfill can outlive it).
"""

import logging
from typing import Any, Dict, Iterator, List, Optional

from requests import HTTPError

from include.connectors.apis.client import ApiClient
from include.connectors.base import ConnectorValidationError, ConnParams

logger = logging.getLogger(__name__)

TOKEN_PATH = "/application/access_token/"
CALLS_PATH = "/v3/calls"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


class CcsClient(ApiClient):
    def __init__(self, conn: ConnParams):
        super().__init__(conn)
        self.tenant = (conn.extra or {}).get("tenant")
        if not self.tenant:
            raise ConnectorValidationError("CCS: the connection's extra needs a tenant, e.g. {\"tenant\": \"acme\"}")
        if not conn.login or not conn.password:
            raise ConnectorValidationError("CCS: the connection needs login = client id and password = client secret")
        self._token: Optional[str] = None

    def calls(self, start: str, finish: str, page_size: int) -> Iterator[List[Dict[str, Any]]]:
        """Pages of call_details_list for calls between start and finish ("YYYY-MM-DD HH:MM:SS")"""
        # limit = the config's batch_size, sent as set - no cap of our own
        params: Dict[str, Any] = {"start_date": start, "finish_date": finish, "limit": page_size}
        while True:
            data = self._get(CALLS_PATH, params)
            records = data.get("call_details_list") or []
            if records:
                yield records
            cursor = data.get("cursor")
            if not records or not cursor or len(records) < params["limit"]:
                break
            params["cursor"] = cursor

    def _get(self, path: str, params: Dict[str, Any]) -> Any:
        for attempt in (1, 2):
            response = self.session.get(f"{self.base_url}{path}", params=params, headers=self._headers(),
                                        timeout=self.timeout)
            if response.status_code == 401 and attempt == 1:
                logger.info("CCS: token rejected (401) - requesting a new one")
                self._token = None
                continue
            response.raise_for_status()
            return response.json()

    def _headers(self) -> Dict[str, str]:
        if self._token is None:
            self._token = self._request_token()
        return {"Authorization": f"Bearer {self._token}", "Tenant": self.tenant}

    def _request_token(self) -> str:
        response = self.session.post(
            f"{self.base_url}{TOKEN_PATH}",
            json={"client_id": self.conn.login, "client_secret": self.conn.password},
            headers={"Tenant": self.tenant, "Content-Type": "application/json"},
            timeout=self.timeout,
        )
        try:
            response.raise_for_status()
        except HTTPError as e:
            raise HTTPError(f"CCS: token request failed ({response.status_code})", response=response) from e
        token = response.json().get("access_token")
        if not token:
            raise ConnectorValidationError("CCS: token response has no access_token")
        logger.info("CCS: new access token")
        return token

    @property
    def session(self):
        session = super().session
        session.auth = None  # Bearer token, not the basic auth ApiClient sets from login/password
        return session
