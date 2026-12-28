# include/connectors/apis/jira/extract.py
"""
Jira Cloud source. Streams (the config's table `name`):

    issues  - incremental on the column whose source_path is fields.updated:
              JQL `updated >= ...` minus a lookback, because JQL dates are
              minute-precision and in the API user's timezone. Re-fetched rows
              are fine with upserts.
    sprints - all sprints of every board of the projects, de-duplicated by id
              (a sprint can sit on several boards). Boards that refuse sprints
              (Kanban boards answer 400) are skipped with a warning.

source_options (override per table):
    lookback_minutes  REQUIRED - how far before the watermark the issues JQL starts
    project_keys      or the connection's project_keys
"""

import logging
from datetime import datetime, timedelta
from typing import Any, Dict, Iterator, List

from requests import HTTPError

from include.connectors.apis.extract import ApiSource
from include.connectors.apis.jira.client import ISSUES_PATH, SPRINTS_PATH, JiraClient
from include.connectors.base import ConnectorValidationError, ReadRequest

logger = logging.getLogger(__name__)


class JiraSource(ApiSource):
    client_class = JiraClient
    client: JiraClient
    STREAMS = {"issues": ISSUES_PATH, "sprints": SPRINTS_PATH}

    def fetch(self, request: ReadRequest) -> Iterator[List[Dict[str, Any]]]:
        if request.endpoint.table == "issues":
            yield from self._issues(request)
        else:
            yield from self._sprints(request)

    def _issues(self, request: ReadRequest) -> Iterator[List[Dict[str, Any]]]:
        jql = f"project in ({', '.join(self._project_keys(request))})"
        if request.incremental_key and request.last_value is not None:
            jql += f' AND updated >= "{self._jql_since(request)}"'
        jql += " ORDER BY updated ASC"

        fields = sorted({
            c.source_path.split(".")[1]
            for c in request.columns
            if c.source_path and c.source_path.startswith("fields.")
        })
        logger.info("Jira issues JQL: %s", jql)
        yield from self.client.search_issues(jql, fields, request.batch_size)

    def _jql_since(self, request: ReadRequest) -> str:
        last = request.last_value
        if not isinstance(last, datetime):
            raise ConnectorValidationError(f"Jira issues: watermark must be a datetime, got {type(last).__name__}")
        lookback = int(request.endpoint.require_option("lookback_minutes", "Jira"))
        return (last - timedelta(minutes=lookback)).strftime("%Y/%m/%d %H:%M")

    def _sprints(self, request: ReadRequest) -> Iterator[List[Dict[str, Any]]]:
        seen = set()
        for board_id in self.client.board_ids(self._project_keys(request), request.batch_size):
            try:
                for page in self.client.sprints(board_id, request.batch_size):
                    fresh = [s for s in page if s.get("id") not in seen]
                    seen.update(s.get("id") for s in fresh)
                    if fresh:
                        yield fresh
            except HTTPError as e:  # Kanban boards answer 400 "does not support sprints" - nothing to read
                logger.warning("Jira: skipping sprints of board %s: %s", board_id, e)

    def _project_keys(self, request: ReadRequest) -> List[str]:
        raw = request.endpoint.options.get("project_keys") or self.conn.extra.get("project_keys")
        keys = raw.split(",") if isinstance(raw, str) else list(raw or [])
        keys = [k.strip() for k in keys if k and k.strip()]
        if not keys:
            raise ConnectorValidationError(
                "Jira: no project_keys - set source_options.project_keys or the connection extra")
        return keys
