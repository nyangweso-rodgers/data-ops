"""include/connectors/apis/: JSON → rows by source_path, the stream ↔ contract endpoint check, and Jira paging."""

from datetime import date, datetime, timezone

import pytest

from include.connectors.apis.extract import extract_json
from include.connectors.apis.jira.client import ISSUES_PATH, SPRINTS_PATH
from include.connectors.apis.jira.extract import JiraSource
from include.connectors.apis.restcountries.client import COUNTRIES_PATH
from include.connectors.apis.restcountries.extract import RestCountriesSource
from include.connectors.apis.worldbank.client import COUNTRIES_PATH as WB_COUNTRIES_PATH
from include.connectors.apis.worldbank.client import INDICATOR_VALUES_PATH as WB_VALUES_PATH
from include.connectors.apis.worldbank.extract import WorldBankSource
from include.connectors.base import ConnectorError, ConnectorValidationError, ConnParams, Endpoint, ReadRequest
from include.models import SourceColumn


def test_extract_json_paths_and_types():
    cols = [
        SourceColumn("id", "id", type="string"),
        SourceColumn("status", "status", type="string", source_path="fields.status.name"),
        SourceColumn("parent", "parent", source_path="fields.parent.key"),
        SourceColumn("updated_at", "updated_at", type="timestamp", source_path="fields.updated"),
    ]
    raw = {"id": "10",
           "fields": {"status": {"name": "Done"}, "parent": None, "updated": "2026-01-02T03:04:05.000+0300"}}
    row = extract_json(raw, cols)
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


# ----------------------------------------------------------------------------
# REST Countries (v5)
# ----------------------------------------------------------------------------

RC_TIMEOUTS = {"connect_timeout": 10, "read_timeout": 60}


class FakeRestCountries(RestCountriesSource):
    """Real source + client, with only the HTTP GET replaced by canned pages"""

    def __init__(self, pages, password="k"):
        super().__init__(ConnParams(host="https://api.restcountries.com", password=password, extra=RC_TIMEOUTS))
        self.pages, self.calls = list(pages), []
        self.client.get = self._get

    def _get(self, path, params=None):
        self.calls.append((path, dict(params or {})))
        return self.pages.pop(0)


def _page(objects, more):
    return {"data": {"objects": objects, "meta": {"count": len(objects), "more": more}}}


def test_restcountries_pages_by_offset_and_asks_only_for_the_contracts_fields():
    source = FakeRestCountries([
        _page([{"codes": {"alpha_3": "KEN"}, "region": "Africa"}, {"codes": {"alpha_3": "TZA"}}], True),
        _page([{"codes": {"alpha_3": "UGA"}}], False),
    ])
    cols = [SourceColumn("alpha_3", "alpha_3", type="string", source_path="codes.alpha_3"),
            SourceColumn("region", "region", type="string")]
    rows = [r["alpha_3"] for batch in source.read(_request("countries", cols, COUNTRIES_PATH, batch_size=2))
            for r in batch]

    assert rows == ["KEN", "TZA", "UGA"]
    assert [params["offset"] for _, params in source.calls] == [0, 2]
    assert source.calls[0][1] == {"limit": 2, "offset": 0, "response_fields": "codes.alpha_3,region"}


COUNTRY_COLS = [
    SourceColumn("alpha_3", "alpha_3", type="string", source_path="codes.alpha_3"),
    SourceColumn("updated", "updated", type="epoch_seconds", source_path="_meta.lastUpdatedTimestamp"),
]


def test_restcountries_fails_when_no_record_carries_a_contract_path():
    """The API ignores unknown response_fields - a typo would otherwise load as an all-null column"""
    source = FakeRestCountries([_page([{"codes": {"alpha_3": "KEN"}, "_meta": {}}], False)])
    cols = [*COUNTRY_COLS, SourceColumn("alpha_3x", "alpha_3x", type="string", source_path="codes.alpha3")]
    with pytest.raises(ConnectorError, match=r"no record on the first page \(1 rows\) has "
                                             r"_meta.lastUpdatedTimestamp, codes.alpha3 - misspelled"):
        list(source.read(_request("countries", cols, COUNTRIES_PATH)))


def test_restcountries_a_null_value_is_not_a_missing_path():
    source = FakeRestCountries([_page([{"codes": {"alpha_3": None}, "_meta": {"lastUpdatedTimestamp": None}}],
                                      False)])
    [[row]] = list(source.read(_request("countries", COUNTRY_COLS, COUNTRIES_PATH)))
    assert row == {"alpha_3": None, "updated": None}


def test_restcountries_sends_the_key_as_a_bearer_token():
    source = FakeRestCountries([])
    assert source.client.session.headers["Authorization"] == "Bearer k"
    assert source.client.session.auth is None


def test_restcountries_needs_an_api_key():
    with pytest.raises(ConnectorValidationError, match="needs password = the API key"):
        FakeRestCountries([], password=None)


def test_restcountries_refuses_an_unexpected_body():
    cols = [SourceColumn("alpha_3", "alpha_3", type="string", source_path="codes.alpha_3")]
    with pytest.raises(ConnectorValidationError, match=r"expected \{data: \{objects"):
        list(FakeRestCountries([[{"name": "x"}]]).read(_request("countries", cols, COUNTRIES_PATH)))


def _country(code, ts):
    return {"codes": {"alpha_3": code}, "_meta": {"lastUpdatedTimestamp": ts}}


WATERMARK = datetime(2026, 12, 24, 15, 52, 48, tzinfo=timezone.utc)  # = 1798127568


def _countries_read(last_value, inclusive=True):
    source = FakeRestCountries([
        _page([_country("OLD", 1798127000), _country("SAME", 1798127568)], True),
        _page([_country("NEW", 1798130000), _country("NUL", None), _country("OLD2", 1)], False),
    ])
    request = _request("countries", COUNTRY_COLS, COUNTRIES_PATH, batch_size=2, incremental_key="updated",
                       last_value=last_value, inclusive=inclusive)
    return source, [[row["alpha_3"] for row in batch] for batch in source.read(request)]


def test_restcountries_without_a_watermark_passes_every_row():
    source, batches = _countries_read(None)
    assert batches == [["OLD", "SAME"], ["NEW", "NUL", "OLD2"]]
    assert "_meta.lastUpdatedTimestamp" in source.calls[0][1]["response_fields"]


@pytest.mark.parametrize("inclusive, expected", [
    (True, [["SAME"], ["NEW", "NUL"]]),  # upsert: >= the watermark; a null key can't be compared, so it passes
    (False, [["NEW", "NUL"]]),  # append: > the watermark; a batch with nothing past it isn't yielded
])
def test_restcountries_fetches_everything_and_passes_only_rows_past_the_watermark(inclusive, expected):
    source, batches = _countries_read(WATERMARK, inclusive)
    assert batches == expected
    assert [params["offset"] for _, params in source.calls] == [0, 2]  # Still the full list


def test_restcountries_a_watermark_of_another_type_fails():
    with pytest.raises(ConnectorValidationError, match="can't compare .* with the saved watermark '2026'"):
        _countries_read("2026")


# ----------------------------------------------------------------------------
# World Bank (Indicators API v2)
# ----------------------------------------------------------------------------

class FakeWorldBank(WorldBankSource):
    """Real source + client, with only the HTTP GET replaced by canned pages"""

    def __init__(self, pages):
        super().__init__(ConnParams(host="https://api.worldbank.org", extra=RC_TIMEOUTS))
        self.pages, self.calls = list(pages), []
        self.client.get = self._get

    def _get(self, path, params=None):
        self.calls.append((path, dict(params or {})))
        return self.pages.pop(0)


def _wb_page(records, page, pages, lastupdated="2026-12-16"):
    return [{"page": page, "pages": pages, "per_page": 2, "total": 0, "lastupdated": lastupdated}, records]


WB_VALUE_COLS = [
    SourceColumn("indicator_id", "indicator_id", type="string", source_path="indicator.id"),
    SourceColumn("country_id", "country_id", type="string", source_path="country.id"),
    SourceColumn("date", "date", type="string"),
    SourceColumn("value", "value", type="number"),
]


def _wb_value(indicator, country, value):
    return {"indicator": {"id": indicator}, "country": {"id": country}, "date": "2023", "value": value}


def _wb_values_request(indicators, date="2000:2025"):
    return _request("indicator_values", WB_VALUE_COLS, WB_VALUES_PATH, batch_size=2,
                    options={"indicators": indicators, "date": date})


def test_worldbank_reads_each_indicator_page_by_page():
    source = FakeWorldBank([
        _wb_page([_wb_value("A", "KE", 1), _wb_value("A", "UG", None)], 1, 2),
        _wb_page([_wb_value("A", "TZ", 3)], 2, 2),
        _wb_page([_wb_value("B", "KE", 4.5)], 1, 1),
    ])
    rows = [(r["indicator_id"], r["country_id"], r["value"])
            for batch in source.read(_wb_values_request(["A", "B"])) for r in batch]

    assert rows == [("A", "KE", 1), ("A", "UG", None), ("A", "TZ", 3), ("B", "KE", 4.5)]
    assert [(path, params["page"]) for path, params in source.calls] == [
        ("/v2/country/all/indicator/A", 1), ("/v2/country/all/indicator/A", 2), ("/v2/country/all/indicator/B", 1)]
    assert source.calls[0][1] == {"date": "2000:2025", "format": "json", "per_page": 2, "page": 1}


def test_worldbank_stamps_each_value_with_its_pages_lastupdated():
    """The records carry no update time - the page header's date is added as _page.lastupdated"""
    cols = WB_VALUE_COLS + [SourceColumn("source_last_updated", "source_last_updated", type="date",
                                         source_path="_page.lastupdated")]
    source = FakeWorldBank([_wb_page([_wb_value("A", "KE", 1)], 1, 1, lastupdated="2026-12-16"),
                            _wb_page([_wb_value("B", "KE", 2)], 1, 1, lastupdated="2026-07-01")])
    request = _request("indicator_values", cols, WB_VALUES_PATH, options={"indicators": ["A", "B"], "date": "2023"})
    dates = [(r["indicator_id"], r["source_last_updated"]) for batch in source.read(request) for r in batch]

    assert dates == [("A", date(2026, 12, 16)), ("B", date(2026, 7, 1))]


def test_worldbank_a_range_without_data_is_no_rows():
    source = FakeWorldBank([[{"page": 0, "pages": 0, "per_page": 0, "total": 0}, None]])
    assert list(source.read(_wb_values_request(["A"], date="2030"))) == []


def test_worldbank_countries_need_no_options():
    cols = [SourceColumn("iso2_code", "iso2_code", type="string", source_path="iso2Code"),
            SourceColumn("latitude", "latitude", type="number")]
    source = FakeWorldBank([_wb_page([{"iso2Code": "KE", "latitude": "-1.2"}, {"iso2Code": "XD", "latitude": ""}],
                                     "1", "1")])
    rows = [r for batch in source.read(_request("countries", cols, WB_COUNTRIES_PATH)) for r in batch]

    assert rows == [{"iso2_code": "KE", "latitude": -1.2}, {"iso2_code": "XD", "latitude": None}]
    assert source.calls == [("/v2/country", {"format": "json", "per_page": 100, "page": 1})]


def test_worldbank_raises_the_apis_refusal():
    """An unknown indicator still answers 200, with a message instead of data - a config problem"""
    source = FakeWorldBank([[{"message": [{"id": "120", "key": "Invalid value", "value": "not valid"}]}]])
    with pytest.raises(ConnectorValidationError, match="refused the request - Invalid value: not valid"):
        list(source.read(_wb_values_request(["NOT.REAL"])))


def test_worldbank_fails_when_no_record_carries_a_contract_path():
    source = FakeWorldBank([_wb_page([{"indicator": {"id": "A"}, "country": {"id": "KE"}, "date": "2023"}], 1, 1)])
    with pytest.raises(ConnectorValidationError, match="indicator_values: no record on the first page .* has value"):
        list(source.read(_wb_values_request(["A"])))


@pytest.mark.parametrize("options, message", [
    ({"date": "2023"}, "source_options.indicators is required"),
    ({"indicators": ["A"]}, "source_options.date is required"),
    ({"indicators": "A", "date": "2023"}, "indicators must be a list of ids"),
])
def test_worldbank_indicator_values_need_indicators_and_date(options, message):
    request = _request("indicator_values", WB_VALUE_COLS, WB_VALUES_PATH, options=options)
    with pytest.raises(ConnectorValidationError, match=message):
        list(FakeWorldBank([]).read(request))


@pytest.mark.parametrize("stream, path", sorted(WorldBankSource.LISTS.items()))
def test_worldbank_lists_are_read_whole_from_their_path(stream, path):
    cols = [SourceColumn("id", "id", type="string")]
    source = FakeWorldBank([_wb_page([{"id": "1"}, {"id": "2"}], 1, 2), _wb_page([{"id": "3"}], 2, 2)])
    rows = [r["id"] for batch in source.read(_request(stream, cols, path, batch_size=2)) for r in batch]

    assert rows == ["1", "2", "3"]
    assert [(p, params["page"]) for p, params in source.calls] == [(path, 1), (path, 2)]
