"""The facade: sk.markets, sk.events (and sk.events.get), sk.pairs, sk.fills,
sk.candles, sk.resolutions, sk.fees, sk.venues and sk.download, over the
generated client in skewtape._generated. Lists come back as Paginated:
iterate for every item across pages, .pages() for the pages themselves,
.first() for the first item. A 429 rate_limited is retried with the server's
Retry-After; every other error, a quota_exceeded 429 included, is a
SkewtapeError with the envelope's fields, raised at once.
"""

from __future__ import annotations

import datetime as dt
import os
import time
from collections.abc import Callable, Iterator
from typing import Any, Generic, TypeVar

import httpx

from . import _generated
from ._generated.api.data import (
    get_market,
    get_matched_event,
    list_candles,
    list_fees,
    list_fills,
    list_markets,
    list_matched_events,
    list_resolutions,
    list_venues,
)
from ._generated.models import (
    Candle,
    Fee,
    Fill,
    ListCandlesRes,
    ListFillsLeg,
    ListMatchedEventsStatus,
    Market,
    MatchedEvent,
    Resolution,
    Venue,
)
from ._generated.types import UNSET, Unset
from .download import download_file, verify_checksums
from .errors import ConfigurationError, NotFoundError, RateLimitError, SkewtapeError, error_from_response, retry_after_seconds
from .version import __version__

DEFAULT_BASE_URL = "https://api.skewtape.com"
ENV_API_KEY = "SKEWTAPE_API_KEY"

T = TypeVar("T")


class Page(Generic[T]):
    """One page of a list: its items and the cursor of the next page, None on
    the last."""

    def __init__(self, items: list[T], next_cursor: str | None):
        self.items = items
        self.next_cursor = next_cursor

    def __iter__(self) -> Iterator[T]:
        return iter(self.items)

    def __len__(self) -> int:
        return len(self.items)


class Paginated(Generic[T]):
    """A list the API pages: iterating yields every item, fetching each page
    as the one before runs out. Nothing is fetched until it is iterated."""

    def __init__(self, fetch: Callable[[str | None], Page[T]], keep: Callable[[T], bool] | None = None):
        self._fetch = fetch
        self._keep = keep

    def pages(self) -> Iterator[Page[T]]:
        """The pages as the API returns them; a client-side filter (markets
        resolved=, pairs) applies to the items of each."""
        cursor: str | None = None
        while True:
            page = self._fetch(cursor)
            if self._keep is not None:
                page = Page([item for item in page.items if self._keep(item)], page.next_cursor)
            yield page
            if not page.next_cursor:
                return
            cursor = page.next_cursor

    def __iter__(self) -> Iterator[T]:
        for page in self.pages():
            yield from page.items

    def first(self) -> T | None:
        """The first item, or None when there is none."""
        return next(iter(self), None)


def _opt(value: Any) -> Any:
    return UNSET if value is None else value


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _utc(value: dt.datetime | None) -> dt.datetime | None:
    """A datetime for the API: a naive one is read as UTC, so it goes out
    with an offset (the server refuses a time without one), as the
    TypeScript client always sends Z."""
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=dt.timezone.utc)
    return value


class _Accessor:
    def __init__(self, sk: Skewtape):
        self._sk = sk


class Markets(_Accessor):
    """sk.markets(venue=..., resolved=...) lists markets; sk.markets.get(venue,
    market_id) reads one. resolved filters on each market's status on the
    client, since the API lists by venue, ids and updated_since: every page
    is still fetched, each a metered call, so pass a venue or market_id with
    it. TODO(decision): a server-side status filter on /v1/markets would make
    resolved= one request per page of results."""

    def __call__(
        self,
        *,
        venue: str | None = None,
        market_id: list[str] | None = None,
        updated_since: dt.datetime | None = None,
        resolved: bool | None = None,
        limit: int = 100,
    ) -> Paginated[Market]:
        def fetch(cursor: str | None) -> Page[Market]:
            parsed = self._sk._call(
                list_markets, venue=_opt(venue), market_id=_opt(market_id), updated_since=_opt(_utc(updated_since)), limit=limit, cursor=_opt(cursor)
            )
            return Page(parsed.data, parsed.next_cursor)

        keep = None if resolved is None else (lambda m: (m.status == "resolved") == resolved)
        return Paginated(fetch, keep)

    def get(self, venue: str, market_id: str) -> Market:
        return self._sk._call(get_market, venue, market_id)


class Events(_Accessor):
    """sk.events(min_confidence=..., resolution_equal=..., venue=..., status=...)
    lists matched events; sk.events.get(event_id) reads one."""

    def __call__(
        self,
        *,
        min_confidence: float | None = None,
        resolution_equal: bool | None = None,
        venue: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> Paginated[MatchedEvent]:
        st = UNSET if status is None else ListMatchedEventsStatus(status)

        def fetch(cursor: str | None) -> Page[MatchedEvent]:
            parsed = self._sk._call(
                list_matched_events,
                min_confidence=_opt(min_confidence),
                resolution_equal=_opt(resolution_equal),
                venue=_opt(venue),
                status=st,
                limit=limit,
                cursor=_opt(cursor),
            )
            return Page(parsed.data, parsed.next_cursor)

        return Paginated(fetch)

    def get(self, event_id: str) -> MatchedEvent:
        return self._sk._call(get_matched_event, event_id)


def active_members(event: MatchedEvent) -> int:
    return sum(1 for m in event.members if m.status == "active")


class Pairs(_Accessor):
    """sk.pairs(...) is sk.events(...) kept to the pairs: a pair is a matched
    event with exactly two active members. sk.pairs.get(event_id) reads one
    and refuses, as a 404 would, an event that is not a pair."""

    def __call__(self, **kwargs: Any) -> Paginated[MatchedEvent]:
        events = self._sk.events(**kwargs)
        return Paginated(events._fetch, lambda e: active_members(e) == 2)

    def get(self, event_id: str) -> MatchedEvent:
        event = self._sk.events.get(event_id)
        n = active_members(event)
        if n != 2:
            raise NotFoundError(f"{event_id} is not a pair: {n} active members", status=404, code="not_found")
        return event


class Fills(_Accessor):
    """sk.fills(event_id=..., since=...) lists fills from since to until (now
    by default), by event or by venue and market, maker legs by default."""

    def __call__(
        self,
        *,
        since: dt.datetime,
        until: dt.datetime | None = None,
        venue: str | None = None,
        market_id: str | None = None,
        event_id: str | None = None,
        leg: str = "maker",
        limit: int = 100,
    ) -> Paginated[Fill]:
        since_, to = _utc(since), _utc(until) or _utc_now()
        leg_ = ListFillsLeg(leg)

        def fetch(cursor: str | None) -> Page[Fill]:
            parsed = self._sk._call(
                list_fills,
                venue=_opt(venue),
                market_id=_opt(market_id),
                event_id=_opt(event_id),
                from_=since_,
                to=to,
                leg=leg_,
                limit=limit,
                cursor=_opt(cursor),
            )
            return Page(parsed.data, parsed.next_cursor)

        return Paginated(fetch)


class Candles(_Accessor):
    """sk.candles(res="1h", since=...) lists candles of one size (1m, 1h or 1d)
    from since to until, by event or by venue and market."""

    def __call__(
        self,
        *,
        res: str,
        since: dt.datetime,
        until: dt.datetime | None = None,
        venue: str | None = None,
        market_id: str | None = None,
        event_id: str | None = None,
        limit: int = 100,
    ) -> Paginated[Candle]:
        since_, to = _utc(since), _utc(until) or _utc_now()
        res_ = ListCandlesRes(res)

        def fetch(cursor: str | None) -> Page[Candle]:
            parsed = self._sk._call(
                list_candles,
                venue=_opt(venue),
                market_id=_opt(market_id),
                event_id=_opt(event_id),
                from_=since_,
                to=to,
                res=res_,
                limit=limit,
                cursor=_opt(cursor),
            )
            return Page(parsed.data, parsed.next_cursor)

        return Paginated(fetch)


class Resolutions(_Accessor):
    """sk.resolutions(venue=..., created_since=...) lists resolution events."""

    def __call__(self, *, venue: str | None = None, created_since: dt.datetime | None = None, limit: int = 100) -> Paginated[Resolution]:
        def fetch(cursor: str | None) -> Page[Resolution]:
            parsed = self._sk._call(list_resolutions, venue=_opt(venue), created_since=_opt(_utc(created_since)), limit=limit, cursor=_opt(cursor))
            return Page(parsed.data, parsed.next_cursor)

        return Paginated(fetch)


class Fees(_Accessor):
    """sk.fees(venue=...) lists the fee schedule rows."""

    def __call__(self, *, venue: str | None = None, limit: int = 100) -> Paginated[Fee]:
        def fetch(cursor: str | None) -> Page[Fee]:
            parsed = self._sk._call(list_fees, venue=_opt(venue), limit=limit, cursor=_opt(cursor))
            return Page(parsed.data, parsed.next_cursor)

        return Paginated(fetch)


class Venues(_Accessor):
    """sk.venues() lists the venues with their rights and flags."""

    def __call__(self) -> list[Venue]:
        return list(self._sk._call(list_venues).data)


class Downloads(_Accessor):
    """sk.download(url, dest, sha256=...) fetches a bundle file, resuming a
    partial download and checking its sha256; sk.download.verify(folder)
    checks a bundle folder against its CHECKSUMS.sha256. The URL comes from
    the dashboard today; an API-key route for it is a decision still open."""

    def __call__(self, url: str, dest: str | os.PathLike[str], *, sha256: str | None = None, on_progress: Callable[[int, int | None], None] | None = None):
        # A plain client: the file host must not see the API key.
        return download_file(url, dest, sha256=sha256, on_progress=on_progress)

    def verify(self, folder: str | os.PathLike[str]):
        return verify_checksums(folder)


class Skewtape:
    """The client. The API key comes from api_key or SKEWTAPE_API_KEY.

        sk = Skewtape()
        for m in sk.markets(venue="kalshi"):
            ...

    An httpx_client you pass is used as it is: the API key and the user agent
    are written into its headers, its own base_url and timeout stay (base_url
    and timeout here apply to the client built otherwise), and close() closes
    it. Tests pass one with a mock transport.
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 30.0,
        max_retries: int = 3,
        httpx_client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        key = api_key or os.environ.get(ENV_API_KEY, "")
        if not key:
            raise ConfigurationError(f"no API key: pass api_key or set {ENV_API_KEY}")
        if max_retries < 0:
            raise ConfigurationError("max_retries must not be negative")
        self.base_url = base_url.rstrip("/")
        self.max_retries = max_retries
        self._sleep = sleep
        headers = {"X-API-Key": key, "User-Agent": f"skewtape-python/{__version__}"}
        client = _generated.Client(base_url=self.base_url, headers=headers, timeout=httpx.Timeout(timeout), raise_on_unexpected_status=False)
        if httpx_client is not None:
            # The injected client carries the headers itself: set_httpx_client
            # replaces the generated client's own, headers included.
            httpx_client.headers.update(headers)
            client = client.set_httpx_client(httpx_client)
        self._client = client
        self.markets = Markets(self)
        self.events = Events(self)
        self.pairs = Pairs(self)
        self.fills = Fills(self)
        self.candles = Candles(self)
        self.resolutions = Resolutions(self)
        self.fees = Fees(self)
        self.venues = Venues(self)
        self.download = Downloads(self)

    def _call(self, op: Any, *args: Any, **kwargs: Any) -> Any:
        """Run one generated operation: its request through the shared httpx
        client; a 429 whose envelope says rate_limited (or carries no
        envelope, as a proxy's would) retried up to max_retries times after
        the server's Retry-After (one second without it); a 2xx parsed by the
        generated code; anything else, a quota_exceeded 429 included, raised
        at once from the error envelope."""
        request = op._get_kwargs(*args, **kwargs)
        http = self._client.get_httpx_client()
        attempt = 0
        while True:
            response = http.request(**request)
            if 200 <= response.status_code < 300:
                return self._parse(op, response)
            err = error_from_response(response.status_code, response.headers, response.content)
            if isinstance(err, RateLimitError) and attempt < self.max_retries:
                attempt += 1
                self._sleep(1.0 if err.retry_after is None else err.retry_after)
                continue
            raise err

    def _parse(self, op: Any, response: httpx.Response) -> Any:
        """The generated parser over a 2xx; a body it cannot read (a value this
        version does not know, such as a new enum member) is a SkewtapeError
        with the request id, not a bare ValueError or KeyError."""
        request_id = response.headers.get("X-Request-Id")
        try:
            parsed = op._parse_response(client=self._client, response=response)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise SkewtapeError(f"a response this client version cannot read ({exc}); update skewtape", status=response.status_code, request_id=request_id) from exc
        if parsed is None:
            raise SkewtapeError(f"HTTP {response.status_code} with no body the client knows", status=response.status_code, request_id=request_id)
        return parsed

    def close(self) -> None:
        self._client.get_httpx_client().close()

    def __enter__(self) -> Skewtape:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


Client = Skewtape

__all__ = ["DEFAULT_BASE_URL", "ENV_API_KEY", "Client", "Page", "Paginated", "Skewtape", "active_members"]
_ = Unset
