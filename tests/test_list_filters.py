"""The list filters, sort and order of sk.markets, sk.resolutions, sk.events
and sk.pairs go to the API as its query parameters, on every page, and a
list built without them names none of them (the API's defaults apply)."""

from __future__ import annotations

import datetime as dt

import httpx
import pytest

import skewtape
from conftest import MockAPI, golden

UTC = dt.timezone.utc
NEW = ("status", "category", "venue_event_id", "close_after", "close_before", "q", "sort", "order", "resolved_after", "resolved_before")


def sent(api: MockAPI, path: str) -> list[httpx.QueryParams]:
    return [r.url.params for r in api.requests if r.url.path == path]


def two_pages(api: MockAPI, path: str, name: str) -> None:
    rows = golden(name)["data"]
    api.pages[path] = [{"_cursor": None, "data": rows, "next_cursor": "c2"}, {"_cursor": "c2", "data": rows, "next_cursor": None}]


def test_markets_send_every_filter_sort_and_order_on_every_page(sk: skewtape.Skewtape, api: MockAPI) -> None:
    two_pages(api, "/v1/markets", "markets")
    markets = sk.markets(
        venue="kalshi",
        status=["open", "closed"],
        category=["Politics", "Sports"],
        venue_event_id="KXEVENT-26NOV03",
        close_after=dt.datetime(2026, 11, 1, tzinfo=UTC),
        close_before=dt.datetime(2026, 11, 8, 12, 30, tzinfo=UTC),
        q='"rate cut" -june',
        sort="close_at",
        order="desc",
    )
    assert len(list(markets)) == 2 * len(golden("markets")["data"])
    first, second = sent(api, "/v1/markets")
    assert "cursor" not in first and second["cursor"] == "c2"
    for p in (first, second):
        assert p["venue"] == "kalshi"
        assert p.get_list("status") == ["open", "closed"]
        assert p.get_list("category") == ["Politics", "Sports"]
        assert p["venue_event_id"] == "KXEVENT-26NOV03"
        assert p["close_after"] == "2026-11-01T00:00:00+00:00"
        assert p["close_before"] == "2026-11-08T12:30:00+00:00"
        assert p["q"] == '"rate cut" -june'
        assert p["sort"] == "close_at"
        assert p["order"] == "desc"


@pytest.mark.parametrize("sort", ["venue", "close_at", "updated_at", "first_seen_at"])
def test_markets_sort_values(sk: skewtape.Skewtape, api: MockAPI, sort: str) -> None:
    list(sk.markets(sort=sort, order="asc"))
    assert sent(api, "/v1/markets")[-1]["sort"] == sort
    assert sent(api, "/v1/markets")[-1]["order"] == "asc"


def test_markets_naive_close_times_are_read_as_utc(sk: skewtape.Skewtape, api: MockAPI) -> None:
    list(sk.markets(close_after=dt.datetime(2026, 11, 1), close_before=dt.datetime(2026, 11, 2)))
    p = sent(api, "/v1/markets")[-1]
    assert p["close_after"] == "2026-11-01T00:00:00+00:00"
    assert p["close_before"] == "2026-11-02T00:00:00+00:00"


def test_a_list_without_the_new_options_names_none_of_them(sk: skewtape.Skewtape, api: MockAPI) -> None:
    list(sk.markets(venue="kalshi"))
    list(sk.resolutions(venue="kalshi"))
    list(sk.events())
    list(sk.pairs())
    for path in ("/v1/markets", "/v1/resolutions", "/v1/matched_events"):
        for p in sent(api, path):
            assert not [k for k in NEW if k in p], f"{path} sent {p}"


def test_markets_resolved_true_is_status_resolved_on_the_server(sk: skewtape.Skewtape, api: MockAPI) -> None:
    two_pages(api, "/v1/markets", "markets")
    markets = list(sk.markets(venue="kalshi", resolved=True))
    # The API filters: what it returns is what the client gives, page by page.
    assert len(markets) == 2 * len(golden("markets")["data"])
    pages = sent(api, "/v1/markets")
    assert len(pages) == 2
    assert all(p.get_list("status") == ["resolved"] for p in pages)


def test_markets_resolved_false_is_the_three_other_statuses(sk: skewtape.Skewtape, api: MockAPI) -> None:
    # The sample's markets are resolved; the mock does not filter, and the
    # client keeps every row the API gave: no filter on the client any more.
    assert len(list(sk.markets(resolved=False))) == len(golden("markets")["data"])
    assert sent(api, "/v1/markets")[-1].get_list("status") == ["open", "closed", "voided"]


def test_markets_resolved_and_status_together_are_refused(sk: skewtape.Skewtape, api: MockAPI) -> None:
    for resolved in (True, False):
        with pytest.raises(skewtape.ConfigurationError, match="resolved or status"):
            sk.markets(resolved=resolved, status=["open"])
    assert api.requests == [], "refused before any request"


def test_a_value_the_api_does_not_know_is_refused_before_any_request(sk: skewtape.Skewtape, api: MockAPI) -> None:
    with pytest.raises(skewtape.ConfigurationError, match="'settled' is not one of closed, open, resolved, voided"):
        sk.markets(status=["settled"])
    with pytest.raises(skewtape.ConfigurationError):
        sk.markets(sort="volume")
    with pytest.raises(skewtape.ConfigurationError):
        sk.resolutions(order="newest")
    with pytest.raises(skewtape.ConfigurationError):
        sk.events(sort="close_at")
    assert api.requests == []


def test_resolutions_send_the_window_sort_and_order_on_every_page(sk: skewtape.Skewtape, api: MockAPI) -> None:
    two_pages(api, "/v1/resolutions", "resolutions")
    rows = sk.resolutions(
        venue="kalshi",
        resolved_after=dt.datetime(2026, 11, 1, tzinfo=UTC),
        resolved_before=dt.datetime(2026, 11, 3),
        sort="resolved_at",
        order="desc",
    )
    assert len(list(rows)) == 2 * len(golden("resolutions")["data"])
    first, second = sent(api, "/v1/resolutions")
    assert second["cursor"] == "c2"
    for p in (first, second):
        assert p["resolved_after"] == "2026-11-01T00:00:00+00:00"
        # A naive time is read as UTC, as created_since is.
        assert p["resolved_before"] == "2026-11-03T00:00:00+00:00"
        assert p["sort"] == "resolved_at"
        assert p["order"] == "desc"
    list(sk.resolutions(sort="venue", order="asc"))
    assert sent(api, "/v1/resolutions")[-1]["sort"] == "venue"
    assert sent(api, "/v1/resolutions")[-1]["order"] == "asc"


def test_matched_event_lists_send_sort_and_order_on_every_page(sk: skewtape.Skewtape, api: MockAPI) -> None:
    event = golden("matched_event")
    api.pages["/v1/matched_events"] = [
        {"_cursor": None, "data": [event], "next_cursor": "c2"},
        {"_cursor": "c2", "data": [dict(event, event_id="st_evt_00002")], "next_cursor": None},
    ]
    assert [e.event_id for e in sk.events(sort="published_at", order="desc")] == [event["event_id"], "st_evt_00002"]
    for p in sent(api, "/v1/matched_events"):
        assert p["sort"] == "published_at"
        assert p["order"] == "desc"
    api.requests.clear()
    # sk.pairs reads /v1/matched_events with the same options.
    assert len(list(sk.pairs(sort="event_id", order="asc"))) == 2
    pages = sent(api, "/v1/matched_events")
    assert len(pages) == 2
    for p in pages:
        assert p["sort"] == "event_id"
        assert p["order"] == "asc"
