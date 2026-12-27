# include/connectors/apis/jira/client.py
"""
Jira Cloud HTTP client: endpoints and the two paging styles Jira uses.

Connection (HTTP): host = https://<site>.atlassian.net, login = email,
password = API token, extra = {"project_keys": "ABC,DEF"}.
"""

import logging
from typing import Any, Dict, Iterator, List

from requests import HTTPError

from include.connectors.apis.client import ApiClient

logger = logging.getLogger(__name__)

# As written in the contracts' source.endpoint ({boardId} is filled per board)
ISSUES_PATH = "/rest/api/3/search/jql"
BOARDS_PATH = "/rest/agile/1.0/board"
SPRINTS_PATH = "/rest/agile/1.0/board/{boardId}/sprint"


class JiraClient(ApiClient):
    """
    Page sizes are the table's batch_size, sent as set - no cap of our own. Jira returns at most
    its own maximum per page (100 issues, 50 boards or sprints) and the paging below follows what
    it returns (nextPageToken / isLast), so a larger batch_size just means Jira's maximum.
    """

    def search_issues(self, jql: str, fields: List[str], page_size: int) -> Iterator[List[Dict[str, Any]]]:
        """ISSUES_PATH - token pagination"""
        params: Dict[str, Any] = {
            "jql": jql,
            "fields": ",".join(fields) or "*navigable",
            "maxResults": page_size,
        }
        while True:
            data = self.get(ISSUES_PATH, params)
            issues = data.get("issues") or []
            if issues:
                yield issues
            token = data.get("nextPageToken")
            if data.get("isLast", not token) or not token:
                break
            params["nextPageToken"] = token

    def board_ids(self, project_keys: List[str], page_size: int) -> List[int]:
        board_ids: List[int] = []
        for key in project_keys:
            try:
                for page in self.paged(BOARDS_PATH, {"projectKeyOrId": key}, page_size):
                    board_ids.extend(b["id"] for b in page if b["id"] not in board_ids)
            except HTTPError as e:  # A project without boards, or one we can't see - skip it, keep the rest
                logger.warning("Jira: skipping boards for project %s: %s", key, e)
        logger.info("Jira: %d boards for projects %s", len(board_ids), project_keys)
        return board_ids

    def sprints(self, board_id: int, page_size: int) -> Iterator[List[Dict[str, Any]]]:
        """All sprints (active, closed, future) of one board"""
        yield from self.paged(SPRINTS_PATH.format(boardId=board_id), {"state": "active,closed,future"}, page_size)

    def paged(self, path: str, params: Dict[str, Any], page_size: int) -> Iterator[List[Dict[str, Any]]]:
        """Agile API - startAt/maxResults pagination"""
        start_at = 0
        while True:
            data = self.get(path, {**params, "startAt": start_at, "maxResults": page_size})
            values = data.get("values") or []
            if values:
                yield values
            if data.get("isLast", True) or not values:
                break
            start_at += len(values)
