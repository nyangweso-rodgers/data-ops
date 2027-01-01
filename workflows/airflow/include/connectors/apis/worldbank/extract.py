# include/connectors/apis/worldbank/extract.py
"""
World Bank source (Indicators API v2). Streams (the config's table `name`):

    countries         - GET /v2/country: every country and aggregate (~296), with region,
                        income level and lending type. Nothing to set.
    indicators        - GET /v2/indicator: every indicator (~29,500) - name, unit, definition,
                        source and topics. Nothing to set. Read it in ONE page (batch_size above
                        the total): the API's last page repeats records from the page before.
    sources           - GET /v2/source: the databases (~71), each with its lastupdated date
    topics            - GET /v2/topic: the themes (21)
    regions           - GET /v2/region: regions and groupings (44)
    income_levels     - GET /v2/incomelevel: income groups (7)
    lending_types     - GET /v2/lendingtype: IBRD, IDA, Blend, not classified (4)
    indicator_values  - GET /v2/country/all/indicator/<id>: one row per indicator, country
                        (or aggregate) and year. source_options:
                          indicators - the indicator ids to read, e.g. [SP.POP.TOTL, NY.GDP.MKTP.CD]
                          date       - the years, as the API takes them: "2023" or "2000:2025"
                        Read one indicator at a time, each in pages of batch_size. Each record
                        gets its page header's `lastupdated` (the date the World Bank last
                        republished the indicator's source) as `_page.lastupdated`, so a
                        contract can load it: the records themselves carry no update time.

The API has no "changed since" filter and no per-row timestamp, so there is no incremental
read: every run re-reads the configured `date` range and upserts it. Narrow the range to read
less; widen it once for a backfill.

A contract path that no record on the first page carries (the key absent - a null value is
fine) fails the read, naming the path: a typo would otherwise load as an all-null column.
"""

import logging
from typing import Any, Dict, Iterator, List

from include.connectors.apis.extract import ApiSource
from include.connectors.apis.worldbank.client import (
    COUNTRIES_PATH,
    INCOME_LEVELS_PATH,
    INDICATOR_VALUES_PATH,
    INDICATORS_PATH,
    LENDING_TYPES_PATH,
    REGIONS_PATH,
    SOURCES_PATH,
    TOPICS_PATH,
    WorldBankClient,
)
from include.connectors.base import ConnectorValidationError, ReadRequest

logger = logging.getLogger(__name__)


class WorldBankSource(ApiSource):
    client_class = WorldBankClient
    client: WorldBankClient
    # Streams read whole from one path, no options
    LISTS = {
        "countries": COUNTRIES_PATH,
        "indicators": INDICATORS_PATH,
        "sources": SOURCES_PATH,
        "topics": TOPICS_PATH,
        "regions": REGIONS_PATH,
        "income_levels": INCOME_LEVELS_PATH,
        "lending_types": LENDING_TYPES_PATH,
    }
    STREAMS = {**LISTS, "indicator_values": INDICATOR_VALUES_PATH}

    def fetch(self, request: ReadRequest) -> Iterator[List[Dict[str, Any]]]:
        paths = [col.source_path or col.name for col in request.columns]
        checked = False
        for page in self._pages(request):
            if not checked:
                _check_paths(request.endpoint.table, page, paths)
                checked = True
            yield page

    def _pages(self, request: ReadRequest) -> Iterator[List[Dict[str, Any]]]:
        path = self.LISTS.get(request.endpoint.table)
        if path:
            for _, records in self.client.pages(path, request.batch_size, {}):
                yield records
            return
        indicators = request.endpoint.require_option("indicators", "World Bank")
        date = str(request.endpoint.require_option("date", "World Bank"))
        if not isinstance(indicators, list) or not all(isinstance(i, str) and i for i in indicators):
            raise ConnectorValidationError(
                f"World Bank indicator_values: source_options.indicators must be a list of ids, got {indicators!r}")
        for indicator in indicators:
            rows = 0
            for meta, records in self.client.pages(INDICATOR_VALUES_PATH.format(indicator=indicator),
                                                   request.batch_size, {"date": date}):
                page = {"lastupdated": meta.get("lastupdated")}
                rows += len(records)
                yield [{**record, "_page": page} for record in records]
            logger.info("World Bank %s (date %s): %d rows", indicator, date, rows)


def _check_paths(stream: str, page: List[Dict[str, Any]], paths: List[str]) -> None:
    missing = [p for p in paths if not any(_has_path(record, p) for record in page)]
    if missing:
        raise ConnectorValidationError(
            f"World Bank {stream}: no record on the first page ({len(page)} rows) has "
            f"{', '.join(missing)} - misspelled in the contract, or the API no longer sends it")


def _has_path(record: Any, path: str) -> bool:
    """Whether every step of a dotted path is present - a null value still counts, a missing key doesn't"""
    value = record
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return False
        value = value[part]
    return True
