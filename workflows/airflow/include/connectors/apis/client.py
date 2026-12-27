# include/connectors/apis/client.py
"""
Base HTTP client for API connectors: one requests.Session with retries and
backoff (incl. 429 + Retry-After), timeouts, and basic auth from ConnParams. The host and
both timeouts come from the connection (connections.yml) - none defaulted here.

Each API subclasses it in apis/<api>/client.py with its endpoints and paging.
"""

from typing import Any, Dict, Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from include.connectors.base import ConnParams


class ApiClient:
    def __init__(self, conn: ConnParams):
        host = conn.require("host").rstrip("/")
        self.conn = conn
        # (connect, read) seconds, as requests takes them
        self.timeout = (int(conn.require("connect_timeout")), int(conn.require("read_timeout")))
        self.base_url = host if "://" in host else f"https://{host}"
        self._session: Optional[requests.Session] = None

    @property
    def session(self) -> requests.Session:
        if self._session is None:
            retry = Retry(
                total=5,
                backoff_factor=2,
                status_forcelist=(429, 500, 502, 503, 504),
                allowed_methods=("GET", "POST"),
                respect_retry_after_header=True,
            )
            session = requests.Session()
            session.mount("https://", HTTPAdapter(max_retries=retry))
            session.mount("http://", HTTPAdapter(max_retries=retry))
            session.headers.update({"Accept": "application/json"})
            if self.conn.login:
                session.auth = (self.conn.login, self.conn.password or "")
            self._session = session
        return self._session

    def get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        response = self.session.get(f"{self.base_url}{path}", params=params, timeout=self.timeout)
        response.raise_for_status()
        return response.json()

    def close(self) -> None:
        if self._session is not None:
            self._session.close()
            self._session = None
