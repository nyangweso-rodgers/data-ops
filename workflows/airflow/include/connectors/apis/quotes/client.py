# include/connectors/apis/quotes/client.py
"""
Quotable HTTP client (https://github.com/lukePeavey/quotable) - a free public API with
no auth, used to test the project end to end.

Connection (HTTP): host = http://api.quotable.io - plain http, because the https
certificate of api.quotable.io has been expired at times.
"""

from typing import Any, Dict, List

from include.connectors.apis.client import ApiClient
from include.connectors.base import ConnectorValidationError

RANDOM_PATH = "/quotes/random"
RANDOM_LIMIT = 50  # The API's maximum per request


class QuotesClient(ApiClient):
    def random_quotes(self, count: int) -> List[Dict[str, Any]]:
        """`count` random quotes (at most RANDOM_LIMIT) - a JSON list of quote objects"""
        data = self.get(RANDOM_PATH, {"limit": max(1, min(count, RANDOM_LIMIT))})
        if not isinstance(data, list):
            raise ConnectorValidationError(f"Quotable {RANDOM_PATH}: expected a list, got {type(data).__name__}")
        return data
