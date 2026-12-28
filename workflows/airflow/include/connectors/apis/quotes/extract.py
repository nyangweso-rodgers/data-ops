# include/connectors/apis/quotes/extract.py
"""
Quotable source - the test pipeline's API. Streams (the config's table `name`):

    random - `count` random quotes per run (source_options.count, REQUIRED, 1-50).
             No incremental_key: every run is a fresh random sample; upserts on the
             quote id keep one row per quote, so the table grows as new quotes come up.
"""

from typing import Any, Dict, Iterator, List

from include.connectors.apis.extract import ApiSource
from include.connectors.apis.quotes.client import RANDOM_LIMIT, RANDOM_PATH, QuotesClient
from include.connectors.base import ConnectorValidationError, ReadRequest


class QuotesSource(ApiSource):
    client_class = QuotesClient
    client: QuotesClient
    STREAMS = {"random": RANDOM_PATH}

    def fetch(self, request: ReadRequest) -> Iterator[List[Dict[str, Any]]]:
        if request.incremental_key:
            raise ConnectorValidationError("Quotable random: no incremental_key - every run is a new random sample")
        count = int(request.endpoint.require_option("count", "Quotable"))
        if not 1 <= count <= RANDOM_LIMIT:
            raise ConnectorValidationError(
                f"Quotable random: source_options.count must be 1-{RANDOM_LIMIT}, got {count}")
        yield self.client.random_quotes(count)
