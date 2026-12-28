# include/connectors/apis/ccs/extract.py
"""
CCS (Call Center Studio) source. Streams (the config's table `name`):

    calls - GET /v3/calls between start_date and finish_date, read in windows of
            window_hours. Incremental on the contract's incremental_key (call_date):
            each run reads from the watermark minus lookback_minutes up to now, so
            calls that finished after the last run are picked up again - re-read
            calls are fine with upserts.

The API's dates carry no offset; they are read and requested as UTC. That is an assumption,
not something the API states - confirm the tenant's timezone before relying on exact times.

source_options (override per table):
    start_date        REQUIRED for the first run (no watermark yet): "YYYY-MM-DD HH:MM:SS"
    lookback_minutes  REQUIRED - how far before the watermark each run starts reading
    window_hours      REQUIRED - one request range; a backfill is split into windows
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator, List

from include.connectors.apis.ccs.client import CALLS_PATH, DATE_FORMAT, CcsClient
from include.connectors.apis.extract import ApiSource
from include.connectors.base import ConnectorValidationError, ReadRequest

logger = logging.getLogger(__name__)


class CcsSource(ApiSource):
    client_class = CcsClient
    client: CcsClient
    STREAMS = {"calls": CALLS_PATH}

    def fetch(self, request: ReadRequest) -> Iterator[List[Dict[str, Any]]]:
        window = timedelta(hours=float(request.endpoint.require_option("window_hours", "CCS")))
        start = self._start(request)
        end = datetime.now(timezone.utc).replace(tzinfo=None)
        logger.info("CCS calls: %s → %s", start, end)

        while start < end:
            finish = min(start + window, end)
            yield from self.client.calls(start.strftime(DATE_FORMAT), finish.strftime(DATE_FORMAT), request.batch_size)
            start = finish

    def _start(self, request: ReadRequest) -> datetime:
        options = request.endpoint.options
        last = request.last_value
        if last is None:
            raw = options.get("start_date")
            if not raw:
                raise ConnectorValidationError("CCS calls: no watermark yet - set source_options.start_date "
                                               "(\"YYYY-MM-DD HH:MM:SS\") for the first run")
            return datetime.strptime(str(raw), DATE_FORMAT)
        if not isinstance(last, datetime):
            raise ConnectorValidationError(f"CCS calls: watermark must be a datetime, got {type(last).__name__}")
        last = last.astimezone(timezone.utc).replace(tzinfo=None) if last.tzinfo else last
        return last - timedelta(minutes=int(request.endpoint.require_option("lookback_minutes", "CCS")))
