"""include/connectors/apis/: JSON → rows by source_path, the stream ↔ contract endpoint check, and Jira paging."""

from datetime import datetime, timezone

import pytest

from include.connectors.apis.extract import extract_row
from include.connectors.apis.jira.client import ISSUES_PATH, SPRINTS_PATH
from include.connectors.apis.jira.extract import JiraSource
from include.connectors.base import ConnectorError, ConnParams, Endpoint, ReadRequest
from include.connectors.records import coerce
from include.loaders.schema import SourceColumn


def test_extract_row_paths_and_types():
    cols = [
        SourceColumn("id", "id", type="string"),
        SourceColumn("status", "status", type="string", source_path="fields.status.name"),
        SourceColumn("parent", "parent", source_path="fields.parent.key"),
        SourceColumn("updated_at", "updated_at", type="timestamp", source_path="fields.updated"),
    ]
    raw = {"id": "10",
           "fields": {"status": {"name": "Done"}, "parent": None, "updated": "2026-01-02T03:04:05.000+0300"}}
    row = extract_row(raw, cols)
    assert row["status"] == "Done" and row["parent"] is None
    assert row["updated_at"] == datetime(2026, 1, 2, 0, 4, 5, tzinfo=timezone.utc)


class FakeJira(JiraSource):
    """Real JiraSource + JiraClient, with only the HTTP GET replaced by canned pages"""

    def __init__(self, pages, extra=None):
        extra = {"project_keys": "AB, CD"} if extra is None else extra
        timeouts = {"connect_timeout": 10, "read_timeout": 60}  # Required on every http connection
        super().__init__(ConnParams(host="example.atlassian.net", extra={**timeouts, **extra}))
        self.pages, self.calls = pages, []
        self.client.get = self._get

    def _get(self, path, params=None):
        self.calls.append((path, dict(params or {})))
        return self.pages[path].pop(0)


def _request(stream, columns, api_endpoint, **kw):
    options = kw.pop("options", {})
    return ReadRequest(Endpoint(None, None, stream, options=options), columns, api_endpoint=api_endpoint,
                       **{"batch_size": 100, **kw})


@pytest.mark.parametrize("stream, api_endpoint, message", [
    ("boards", "/rest/agile/1.0/board", r"unknown stream 'boards'. Available: \['issues', 'sprints'\]"),
    ("issues", SPRINTS_PATH, "stream 'issues' reads /rest/api/3/search/jql, but its contract's source.endpoint is"),
    ("issues", None, "but its contract's source.endpoint is None"),
])
def test_stream_must_match_the_contracts_endpoint(stream, api_endpoint, message):
    jira = FakeJira({})
    with pytest.raises(ConnectorError, match=message):
        list(jira.read(_request(stream, [SourceColumn("id", "id")], api_endpoint)))
    assert jira.calls == []  # Refused before any request


def test_issues_token_pagination_and_incremental_jql():
    jira = FakeJira({ISSUES_PATH: [
        {"issues": [{"id": "1"}], "nextPageToken": "t2", "isLast": False},
        {"issues": [{"id": "2"}], "isLast": True},
    ]})
    cols = [SourceColumn("id", "id"), SourceColumn("updated_at", "updated_at", source_path="fields.updated")]
    request = _request("issues", cols, ISSUES_PATH, options={"lookback_minutes": 60}, batch_size=500,
                       incremental_key="updated_at", last_value=datetime(2026, 1, 10, 12, 0))

    assert [r["id"] for batch in jira.read(request) for r in batch] == ["1", "2"]
    first, second = jira.calls[0][1], jira.calls[1][1]
    assert first["jql"] == 'project in (AB, CD) AND updated >= "2026/01/10 11:00" ORDER BY updated ASC'
    assert first["fields"] == "updated" and first["maxResults"] == 500  # batch_size, sent as set
    assert second["nextPageToken"] == "t2"
    assert jira.client.base_url == "https://example.atlassian.net"


def test_sprints_dedupe_across_boards():
    jira = FakeJira({
        "/rest/agile/1.0/board": [{"values": [{"id": 1}, {"id": 2}], "isLast": True},
                                  {"values": [{"id": 2}], "isLast": True}],
        "/rest/agile/1.0/board/1/sprint": [{"values": [{"id": 10}, {"id": 11}], "isLast": True}],
        "/rest/agile/1.0/board/2/sprint": [{"values": [{"id": 11}, {"id": 12}], "isLast": True}],
    })
    request = _request("sprints", [SourceColumn("id", "id")], SPRINTS_PATH)
    assert [r["id"] for batch in jira.read(request) for r in batch] == [10, 11, 12]


def test_requires_project_keys():
    jira = FakeJira({}, extra={})
    with pytest.raises(ConnectorError, match="no project_keys"):
        list(jira.read(_request("issues", [SourceColumn("id", "id")], ISSUES_PATH)))


@pytest.mark.parametrize("value, expected", [
    (1, True), (0, False), ("1", True), ("0", False), (True, True), (None, None),
])
def test_flags_read_as_booleans(value, expected):
    assert coerce(value, "flag") is expected


@pytest.mark.parametrize("value", [2, "yes", "", -1])
def test_a_flag_outside_0_1_breaks_the_contract(value):
    with pytest.raises(ValueError, match="the contract's flag type takes 0 or 1"):
        coerce(value, "flag")


def test_a_source_option_is_never_defaulted():
    endpoint = Endpoint(None, None, "calls", options={"window_hours": 24})
    assert endpoint.require_option("window_hours", "CCS") == 24
    with pytest.raises(ConnectorError, match="CCS 'calls': source_options.lookback_minutes is required"):
        endpoint.require_option("lookback_minutes", "CCS")


def test_api_timeouts_come_from_the_connection():
    from include.connectors.apis.client import ApiClient

    conn = ConnParams(host="api.example.com", extra={"connect_timeout": 5, "read_timeout": 30}, conn_id="api")
    assert ApiClient(conn).timeout == (5, 30)
    with pytest.raises(ConnectorError, match="connection api has no read_timeout"):
        ApiClient(ConnParams(host="api.example.com", extra={"connect_timeout": 5}, conn_id="api"))
