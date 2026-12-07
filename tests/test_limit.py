"""limit is the most items a list returns, and page_size how many one request
asks for (0.1.13). Until 0.1.12 limit was the page size and a list always ran
to its end, so list(sk.markets(limit=2)) read every market, two at a time.

The rules are tested on Paginated with a counted fetch, then through the
client's own requests against a mock that pages by limit and cursor as the
API does, and on the Kalshi client's two lists."""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest

import skewtape
from conftest import KALSHI_PREFIX, KalshiMock, MockAPI, golden
from skewtape import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE, Page, Paginated
from test_kalshi import client as kalshi_client


class Source:
    """A list of n numbers served a page at a time, as the API serves one:
    at most size items from the cursor, and the cursor of the next page
    while items are left. It keeps the size each request asked for. short
    serves that many at most, whatever is asked, as a server that pages
    smaller than asked would. As the API does, it refuses a size outside 1
    to 1,000; and it refuses to be read past its end over and over, so a
    list that does not stop fails its test where it would spin."""

    def __init__(self, n: int, short: int | None = None):
        self.n = n
        self.short = short
        self.sizes: list[int] = []
        self.cursors: list[str | None] = []

    def fetch(self, cursor: str | None, size: int) -> Page[int]:
        assert 1 <= size <= MAX_PAGE_SIZE, f"a request for {size} items: the API serves 1 to {MAX_PAGE_SIZE}"
        assert len(self.sizes) <= self.n, f"request {len(self.sizes) + 1} of a list of {self.n}: it does not end"
        self.sizes.append(size)
        self.cursors.append(cursor)
        start = int(cursor or 0)
        end = min(start + (size if self.short is None else min(size, self.short)), self.n)
        return Page(list(range(start, end)), str(end) if end < self.n else None)


def test_limit_two_is_two_items_in_one_request() -> None:
    src = Source(5_000)
    assert list(Paginated(src.fetch, limit=2)) == [0, 1]
    assert src.sizes == [2], "one request, asking for the two"


def test_limit_with_a_page_size_asks_for_what_is_left_last() -> None:
    src = Source(5_000)
    got = list(Paginated(src.fetch, limit=250, page_size=100))
    assert got == list(range(250))
    assert src.sizes == [100, 100, 50], "three requests, the last asking 50"
    assert src.cursors == [None, "100", "200"]


def test_limit_without_a_page_size_is_one_request_up_to_the_largest_page() -> None:
    src = Source(5_000)
    assert len(list(Paginated(src.fetch, limit=250))) == 250
    assert src.sizes == [250]
    src = Source(5_000)
    assert len(list(Paginated(src.fetch, limit=MAX_PAGE_SIZE))) == MAX_PAGE_SIZE
    assert src.sizes == [1000]
    src = Source(5_000)
    assert list(Paginated(src.fetch, limit=2_500)) == list(range(2_500))
    assert src.sizes == [1000, 1000, 500], "past the largest page: as few requests as it takes"


def test_no_limit_is_every_item_in_default_pages() -> None:
    src = Source(230)
    assert list(Paginated(src.fetch)) == list(range(230))
    assert src.sizes == [DEFAULT_PAGE_SIZE] * 3 == [100, 100, 100]
    src = Source(2_300)
    assert list(Paginated(src.fetch, page_size=1000)) == list(range(2_300))
    assert src.sizes == [1000, 1000, 1000], "page_size changes the requests, not the items"


def test_first_is_one_request_for_one_item() -> None:
    src = Source(5_000)
    assert Paginated(src.fetch).first() == 0
    assert src.sizes == [1]
    src = Source(5_000)
    assert Paginated(src.fetch, limit=50, page_size=25).first() == 0
    assert src.sizes == [1]
    src = Source(0)
    assert Paginated(src.fetch).first() is None
    assert src.sizes == [1]


def test_a_limit_past_the_end_stops_at_the_end() -> None:
    src = Source(30)
    assert list(Paginated(src.fetch, limit=100)) == list(range(30))
    assert src.sizes == [100], "the last page has no cursor: no request after it"
    src = Source(250)
    assert list(Paginated(src.fetch, limit=400, page_size=100)) == list(range(250))
    assert src.sizes == [100, 100, 100]


def test_a_server_that_pages_smaller_is_asked_for_what_is_left() -> None:
    src = Source(5_000, short=40)
    assert list(Paginated(src.fetch, limit=100)) == list(range(100))
    assert src.sizes == [100, 60, 20]


def test_pages_stop_at_the_limit_and_say_where_to_go_on() -> None:
    src = Source(5_000)
    pages = list(Paginated(src.fetch, limit=250, page_size=100).pages())
    assert [len(p) for p in pages] == [100, 100, 50]
    assert [p.next_cursor for p in pages] == ["100", "200", "250"], "the last page ends where the API's does: its cursor goes on from there"
    assert list(Paginated(Source(5_000).fetch, limit=3).pages())[0].items == [0, 1, 2]

    # A server that sends more than asked: the page is cut, and its cursor,
    # which would skip what was cut, is not passed on.
    calls: list[int] = []

    def generous(cursor: str | None, size: int) -> Page[int]:
        calls.append(size)
        assert len(calls) <= 3, "a list of 4 from pages of 10 does not end"
        return Page(list(range(10)), "10")

    pages = list(Paginated(generous, limit=4).pages())
    assert [p.items for p in pages] == [[0, 1, 2, 3]]
    assert pages[0].next_cursor is None
    assert calls == [4]


def test_a_filtered_list_asks_for_whole_pages_and_counts_what_it_keeps() -> None:
    src = Source(5_000)
    evens = Paginated(src.fetch, lambda n: n % 2 == 0, limit=3)
    assert list(evens) == [0, 2, 4]
    assert src.sizes == [100], "the filter runs here: a page of two would keep one"
    src = Source(5_000)
    rare = Paginated(src.fetch, lambda n: n % 150 == 149, limit=2, page_size=100)
    assert list(rare) == [149, 299]
    assert src.sizes == [100, 100, 100]
    src = Source(5_000)
    pages = list(Paginated(src.fetch, lambda n: n % 2 == 0, limit=3).pages())
    assert pages[0].items == [0, 2, 4] and pages[0].next_cursor is None, "cut inside the API's page"
    src = Source(300)
    assert Paginated(src.fetch, lambda n: n > 150).first() == 151
    assert src.sizes == [100, 100]


@pytest.mark.parametrize("limit", [0, -1, 2.5, True, "2"])
def test_a_limit_that_is_no_count_is_refused_before_any_request(limit: Any) -> None:
    src = Source(10)
    with pytest.raises(skewtape.ConfigurationError, match="limit is the most items"):
        Paginated(src.fetch, limit=limit)
    assert src.sizes == []


@pytest.mark.parametrize("page_size", [0, -5, 1001, 1.5, True, "100"])
def test_a_page_size_the_api_does_not_serve_is_refused_before_any_request(page_size: Any) -> None:
    src = Source(10)
    with pytest.raises(skewtape.ConfigurationError, match="page_size is how many items one request asks for: 1 to 1000"):
        Paginated(src.fetch, page_size=page_size)
    assert src.sizes == []
    assert list(Paginated(Source(10).fetch, page_size=1)) == list(range(10))
    assert list(Paginated(Source(10).fetch, page_size=1000)) == list(range(10))


def test_what_was_asked_can_be_read_back() -> None:
    p = Paginated(Source(1).fetch, limit=7, page_size=3)
    assert (p.limit, p.page_size) == (7, 3)
    p = Paginated(Source(1).fetch)
    assert (p.limit, p.page_size) == (None, None)


# ---- through the client's own requests -------------------------------------


SINCE = dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc)
UNTIL = dt.datetime(2026, 11, 2, tzinfo=dt.timezone.utc)


def many(n: int) -> list[dict]:
    """n markets in the golden's shape, each with its own id."""
    row = golden("markets")["data"][0]
    return [dict(row, market_id=f"KXMANY-{i:04d}") for i in range(n)]


def asked(api: MockAPI, path: str) -> list[str | None]:
    """The limit each request to path carried."""
    return [r.url.params.get("limit") for r in api.requests if r.url.path == path]


def test_markets_limit_two_is_two_markets_in_one_call(sk: skewtape.Skewtape, api: MockAPI) -> None:
    api.paged["/v1/markets"] = many(730)
    markets = list(sk.markets(limit=2))
    assert [m.market_id for m in markets] == ["KXMANY-0000", "KXMANY-0001"]
    assert asked(api, "/v1/markets") == ["2"], "one call, where 0.1.12 made 365"


def test_markets_limit_with_a_page_size(sk: skewtape.Skewtape, api: MockAPI) -> None:
    api.paged["/v1/markets"] = many(730)
    markets = list(sk.markets(limit=250, page_size=100))
    assert [m.market_id for m in markets] == [f"KXMANY-{i:04d}" for i in range(250)]
    assert asked(api, "/v1/markets") == ["100", "100", "50"]
    cursors = [r.url.params.get("cursor") for r in api.requests if r.url.path == "/v1/markets"]
    assert cursors == [None, "100", "200"]


def test_markets_without_a_limit_iterate_every_page(sk: skewtape.Skewtape, api: MockAPI) -> None:
    api.paged["/v1/markets"] = many(730)
    assert len(list(sk.markets())) == 730
    assert asked(api, "/v1/markets") == ["100"] * 8
    api.requests.clear()
    assert len(list(sk.markets(page_size=500))) == 730
    assert asked(api, "/v1/markets") == ["500", "500"]


def test_first_is_one_call(sk: skewtape.Skewtape, api: MockAPI) -> None:
    api.paged["/v1/markets"] = many(730)
    first = sk.markets().first()
    assert first is not None and first.market_id == "KXMANY-0000"
    assert asked(api, "/v1/markets") == ["1"]


@pytest.mark.parametrize(
    ("name", "path", "kwargs"),
    [
        ("events", "/v1/matched_events", {}),
        ("fills", "/v1/fills", {"venue": "kalshi", "market_id": "KXSAMPLE-26NOV05-A", "since": SINCE, "until": UNTIL}),
        ("candles", "/v1/candles", {"venue": "kalshi", "market_id": "KXSAMPLE-26NOV05-A", "res": "1h", "since": SINCE, "until": UNTIL}),
        ("resolutions", "/v1/resolutions", {}),
        ("fees", "/v1/fees", {}),
    ],
)
def test_every_list_takes_the_limit_and_the_page_size(sk: skewtape.Skewtape, api: MockAPI, name: str, path: str, kwargs: dict[str, Any]) -> None:
    golden_name = {"events": "matched_events"}.get(name, name)
    row = golden(golden_name)["data"][0]
    api.paged[path] = [row] * 40
    lister = getattr(sk, name)
    assert len(list(lister(limit=2, **kwargs))) == 2
    assert asked(api, path) == ["2"]
    api.requests.clear()
    assert len(list(lister(limit=25, page_size=10, **kwargs))) == 25
    assert asked(api, path) == ["10", "10", "5"]
    api.requests.clear()
    assert len(list(lister(page_size=30, **kwargs))) == 40
    assert asked(api, path) == ["30", "30"]
    with pytest.raises(skewtape.ConfigurationError):
        lister(limit=0, **kwargs)
    with pytest.raises(skewtape.ConfigurationError):
        lister(page_size=1001, **kwargs)


def test_sk_pairs_caps_what_it_returns_and_asks_for_whole_pages(sk: skewtape.Skewtape, api: MockAPI) -> None:
    event = golden("matched_event")
    three = dict(event, event_id="st_evt_three", members=event["members"] + [dict(event["members"][0], venue="limitless")])
    two = [dict(event, event_id=f"st_evt_two_{i}") for i in range(5)]
    api.paged["/v1/matched_events"] = [three, two[0], three, two[1], two[2], two[3], two[4]]
    got = list(sk.pairs(limit=2))
    assert [e.event_id for e in got] == ["st_evt_two_0", "st_evt_two_1"]
    assert asked(api, "/v1/matched_events") == ["100"], "the filter runs here: a page of two events would keep one"
    api.requests.clear()
    assert [e.event_id for e in sk.pairs(limit=2, page_size=3)] == ["st_evt_two_0", "st_evt_two_1"]
    assert asked(api, "/v1/matched_events") == ["3", "3"]
    api.requests.clear()
    assert len(list(sk.pairs())) == 5


def test_kalshi_lists_take_the_limit_too(kalshi_api: KalshiMock) -> None:
    k = kalshi_client(kalshi_api)
    page1 = golden("kalshi/markets_page1")["markets"]
    markets = list(k.markets(status="open", limit=2))
    assert [m.ticker for m in markets] == [m["ticker"] for m in page1[:2]]
    (only,) = kalshi_api.requests
    assert only.url.path == KALSHI_PREFIX + "/markets"
    assert only.url.params["limit"] == "2" and "cursor" not in only.url.params

    kalshi_api.requests.clear()
    trades = list(k.trades(ticker="KXSAMPLE-26NOV05-A", limit=1))
    assert len(trades) == 1
    (only,) = kalshi_api.requests
    assert only.url.params["limit"] == "1"

    kalshi_api.requests.clear()
    assert k.markets(status="open").first() is not None
    assert [r.url.params["limit"] for r in kalshi_api.requests] == ["1"]

    kalshi_api.requests.clear()
    everything = list(k.markets(status="open"))
    assert len(everything) == len(page1) + len(golden("kalshi/markets_page2")["markets"])
    assert [r.url.params["limit"] for r in kalshi_api.requests] == ["100", "100"], "no limit: every page"
    with pytest.raises(skewtape.ConfigurationError):
        k.trades(limit=0)
