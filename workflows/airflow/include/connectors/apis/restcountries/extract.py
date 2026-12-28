# include/connectors/apis/restcountries/extract.py
"""
REST Countries source (v5). Streams (the config's table `name`):

    countries - every country, read in pages of batch_size (limit/offset). Asks only for
                the contract's source paths (response_fields).

The API has no "updated since" filter (updated_since, filters and sorting on
_meta.lastUpdatedTimestamp are all ignored), so every run fetches the full list (~250 rows).
With an incremental_key the watermark is applied here instead: only rows whose key is past it
(>= for upserts, > otherwise) are passed on, so unchanged countries are never rewritten. A row
whose key is null can't be compared and is always passed on. No watermark yet = every row.

The API ignores response_fields names it doesn't know, so a misspelled source_path would
load as an all-null column. The first page is checked instead: a contract path that no record
on it carries (the key itself absent - a null value is fine) fails the read, naming the path.
"""

import logging
from typing import Any, Dict, Iterator, List

from include.connectors.apis.extract import ApiSource
from include.connectors.apis.restcountries.client import COUNTRIES_PATH, RestCountriesClient
from include.connectors.base import ConnectorValidationError, ReadRequest
from include.models import Row

logger = logging.getLogger(__name__)


class RestCountriesSource(ApiSource):
    client_class = RestCountriesClient
    client: RestCountriesClient
    STREAMS = {"countries": COUNTRIES_PATH}

    def read(self, request: ReadRequest) -> Iterator[List[Row]]:
        """The parsed rows, past the watermark when there is one - the comparison needs parsed values"""
        key, last = request.incremental_key, request.last_value
        if not key or last is None:
            yield from super().read(request)
            return
        fetched = passed = 0
        for batch in super().read(request):
            changed = [row for row in batch if row.get(key) is None or _past(row[key], last, request.inclusive)]
            fetched, passed = fetched + len(batch), passed + len(changed)
            if changed:
                yield changed
        logger.info("REST Countries countries: fetched %d, %d with %s %s %s", fetched, passed, key,
                    ">=" if request.inclusive else ">", last)

    def fetch(self, request: ReadRequest) -> Iterator[List[Dict[str, Any]]]:
        paths = [col.source_path or col.name for col in request.columns]
        for page_number, page in enumerate(self.client.countries(request.batch_size, paths)):
            if page_number == 0:
                self._check_paths(page, paths)
            yield page

    @staticmethod
    def _check_paths(page: List[Dict[str, Any]], paths: List[str]) -> None:
        missing = [p for p in paths if not any(_has_path(record, p) for record in page)]
        if missing:
            raise ConnectorValidationError(
                f"REST Countries countries: no record on the first page ({len(page)} rows) has "
                f"{', '.join(missing)} - misspelled in the contract, or the API no longer sends it"
            )


def _past(value: Any, last: Any, inclusive: bool) -> bool:
    try:
        return value >= last if inclusive else value > last
    except TypeError as e:  # e.g. the contract's type changed since the watermark was saved
        raise ConnectorValidationError(
            f"REST Countries countries: can't compare {value!r} with the saved watermark {last!r}") from e


def _has_path(record: Any, path: str) -> bool:
    """Whether every step of a dotted path is present - a null value still counts, a missing key doesn't"""
    value = record
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return False
        value = value[part]
    return True
