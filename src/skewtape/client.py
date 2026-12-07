"""The facade: sk.markets, sk.events (and sk.events.get), sk.pairs, sk.fills,
sk.candles, sk.resolutions, sk.fees, sk.venues, sk.download and sk.quote
(skewtape.quote), over the generated client in skewtape._generated; sk.kalshi()
is the optional live Kalshi client (skewtape.kalshi), apart from the API. Lists
come back as Paginated: iterate for the items across pages, .pages() for the
pages themselves, .first() for the first item. limit is the most items a list
returns (sk.markets(limit=2) is two markets, in one request), and with none
it is every item; page_size is how many one request asks for
(skewtape.paginated). A 429 rate_limited is retried with the server's
Retry-After; every other error, a quota_exceeded 429 included, is a
SkewtapeError with the envelope's fields, raised at once. sk.route builds an
unsigned order with the developer's own code (skewtape.route) and sk.geoblock
asks a venue's own geoblock check (skewtape.geoblock); neither sends the API
key.
"""

from __future__ import annotations

import datetime as dt
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from . import _generated, geoblock
from ._generated.api.data import (
    get_market,
    get_matched_event,
    list_candles,
    list_fees,
    list_bundles,
    list_fills,
    list_markets,
    list_matched_events,
    list_resolutions,
    list_venues,
    post_download_url,
)
from ._generated.models import (
    Bundle,
    Candle,
    DownloadURL,
    DownloadURLRequest,
    Fee,
    Fill,
    ListCandlesRes,
    ListFillsLeg,
    ListMarketsOrder,
    ListMarketsSort,
    ListMarketsStatusItem,
    ListMatchedEventsOrder,
    ListMatchedEventsSort,
    ListMatchedEventsStatus,
    ListResolutionsOrder,
    ListResolutionsSort,
    Market,
    MatchedEvent,
    Resolution,
    Venue,
)
from ._generated.types import UNSET, Unset
from .download import _sha256_of, download_file, verify_checksums
from .backtest import CANDLE_SECONDS, BacktestResult, Trade, run_backtest, settled_at
from .errors import ConfigurationError, NotFoundError, RateLimitError, SkewtapeError, error_from_response
from .kalshi import Kalshi
from .paginated import Page, Paginated
from .quote import Quote
from .route import route
from .stream import Stream, feed_url
from .version import __version__

DEFAULT_BASE_URL = "https://api.skewtape.com"
ENV_API_KEY = "SKEWTAPE_API_KEY"

def _opt(value: Any) -> Any:
    return UNSET if value is None else value


def _enum(kind: Any, value: str | None) -> Any:
    """A sort, order or status as the generated enum, read when the list is
    built (a value the API does not know is a ConfigurationError there,
    naming the ones it does), UNSET when not given: the API's own default
    applies, and the query does not name it."""
    if value is None:
        return UNSET
    # The generated enums keep a value they do not name, so that a response
    # with a value a later API version added still decodes. A request is
    # held to the values this version names.
    if value not in [k.value for k in kind]:
        known = ", ".join(str(k.value) for k in kind)
        raise ConfigurationError(f"{value!r} is not one of {known}")
    return kind(value)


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
    """sk.markets(venue=..., status=[...], q=...) lists markets;
    sk.markets.get(venue, market_id) reads one. The filters are the API's:
    status (any of open, closed, resolved and voided), category (exact
    labels, at most 20), venue_event_id (with venue), close_after and
    close_before (close_at at or after the one, before the other), and q (a
    keyword search on the question, 1 to 100 characters). sort is venue (the
    default), close_at, updated_at or first_seen_at; order is asc (the
    default) or desc. resolved=True is status=["resolved"] and resolved=False
    the three others, filtered on the server like status, so one request per
    page of results; pass resolved or status, not both (a
    ConfigurationError)."""

    def __call__(
        self,
        *,
        venue: str | None = None,
        market_id: list[str] | None = None,
        updated_since: dt.datetime | None = None,
        status: list[str] | None = None,
        category: list[str] | None = None,
        venue_event_id: str | None = None,
        close_after: dt.datetime | None = None,
        close_before: dt.datetime | None = None,
        q: str | None = None,
        sort: str | None = None,
        order: str | None = None,
        resolved: bool | None = None,
        limit: int | None = None,
        page_size: int | None = None,
    ) -> Paginated[Market]:
        if resolved is not None:
            if status is not None:
                raise ConfigurationError("pass resolved or status, not both: resolved=True is status=['resolved'], resolved=False the three others")
            status = ["resolved"] if resolved else ["open", "closed", "voided"]
        st = UNSET if status is None else [_enum(ListMarketsStatusItem, s) for s in status]
        sort_, order_ = _enum(ListMarketsSort, sort), _enum(ListMarketsOrder, order)

        def fetch(cursor: str | None, size: int) -> Page[Market]:
            parsed = self._sk._call(
                list_markets,
                venue=_opt(venue),
                market_id=_opt(market_id),
                updated_since=_opt(_utc(updated_since)),
                status=st,
                category=_opt(category),
                venue_event_id=_opt(venue_event_id),
                close_after=_opt(_utc(close_after)),
                close_before=_opt(_utc(close_before)),
                q=_opt(q),
                sort=sort_,
                order=order_,
                limit=size,
                cursor=_opt(cursor),
            )
            return Page(parsed.data, parsed.next_cursor)

        return Paginated(fetch, limit=limit, page_size=page_size)

    def get(self, venue: str, market_id: str) -> Market:
        return self._sk._call(get_market, venue, market_id)


class Events(_Accessor):
    """sk.events(min_confidence=..., resolution_equal=..., venue=..., status=...)
    lists matched events; sk.events.get(event_id) reads one. sort is event_id
    (the default) or published_at; order is asc (the default) or desc.

    Each link flag is a filter too (same_subject, same_measure,
    same_comparator, same_threshold, same_day, same_time, same_source,
    same_outcomes, same_void_rules, same_other_terms): True keeps the events
    whose every link has the flag true, False those with at least one link
    where it is false. An event where the flag is not known (None) on a link,
    and false on none, matches neither, and an event with no link on record
    matches neither.

    matched_after_resolution=False keeps the events published while a member
    market was still open, True those first published after every member
    already had its final word: a backtest that must not use a match nobody
    had while the markets traded passes False."""

    def __call__(
        self,
        *,
        min_confidence: float | None = None,
        resolution_equal: bool | None = None,
        venue: str | None = None,
        status: str | None = None,
        same_subject: bool | None = None,
        same_measure: bool | None = None,
        same_comparator: bool | None = None,
        same_threshold: bool | None = None,
        same_day: bool | None = None,
        same_time: bool | None = None,
        same_source: bool | None = None,
        same_outcomes: bool | None = None,
        same_void_rules: bool | None = None,
        same_other_terms: bool | None = None,
        matched_after_resolution: bool | None = None,
        sort: str | None = None,
        order: str | None = None,
        limit: int | None = None,
        page_size: int | None = None,
    ) -> Paginated[MatchedEvent]:
        st = UNSET if status is None else ListMatchedEventsStatus(status)
        sort_, order_ = _enum(ListMatchedEventsSort, sort), _enum(ListMatchedEventsOrder, order)

        def fetch(cursor: str | None, size: int) -> Page[MatchedEvent]:
            parsed = self._sk._call(
                list_matched_events,
                min_confidence=_opt(min_confidence),
                resolution_equal=_opt(resolution_equal),
                venue=_opt(venue),
                status=st,
                same_subject=_opt(same_subject),
                same_measure=_opt(same_measure),
                same_comparator=_opt(same_comparator),
                same_threshold=_opt(same_threshold),
                same_day=_opt(same_day),
                same_time=_opt(same_time),
                same_source=_opt(same_source),
                same_outcomes=_opt(same_outcomes),
                same_void_rules=_opt(same_void_rules),
                same_other_terms=_opt(same_other_terms),
                matched_after_resolution=_opt(matched_after_resolution),
                sort=sort_,
                order=order_,
                limit=size,
                cursor=_opt(cursor),
            )
            return Page(parsed.data, parsed.next_cursor)

        return Paginated(fetch, limit=limit, page_size=page_size)

    def get(self, event_id: str) -> MatchedEvent:
        return self._sk._call(get_matched_event, event_id)


def active_members(event: MatchedEvent) -> int:
    return sum(1 for m in event.members if m.status == "active")


class Pairs(_Accessor):
    """sk.pairs(...) is sk.events(...) kept to the pairs: a pair is a matched
    event with exactly two active members. sk.pairs.get(event_id) reads one
    and refuses, as a 404 would, an event that is not a pair. limit counts
    the events returned; the filter runs here, so each request asks for a
    whole page of events (page_size, 100 by default) whatever the limit."""

    def __call__(self, **kwargs: Any) -> Paginated[MatchedEvent]:
        events = self._sk.events(**kwargs)
        return Paginated(events._fetch, lambda e: active_members(e) == 2, limit=events.limit, page_size=events.page_size)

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
        limit: int | None = None,
        page_size: int | None = None,
    ) -> Paginated[Fill]:
        since_, to = _utc(since), _utc(until) or _utc_now()
        leg_ = ListFillsLeg(leg)

        def fetch(cursor: str | None, size: int) -> Page[Fill]:
            parsed = self._sk._call(
                list_fills,
                venue=_opt(venue),
                market_id=_opt(market_id),
                event_id=_opt(event_id),
                from_=since_,
                to=to,
                leg=leg_,
                limit=size,
                cursor=_opt(cursor),
            )
            return Page(parsed.data, parsed.next_cursor)

        return Paginated(fetch, limit=limit, page_size=page_size)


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
        limit: int | None = None,
        page_size: int | None = None,
    ) -> Paginated[Candle]:
        since_, to = _utc(since), _utc(until) or _utc_now()
        res_ = ListCandlesRes(res)

        def fetch(cursor: str | None, size: int) -> Page[Candle]:
            parsed = self._sk._call(
                list_candles,
                venue=_opt(venue),
                market_id=_opt(market_id),
                event_id=_opt(event_id),
                from_=since_,
                to=to,
                res=res_,
                limit=size,
                cursor=_opt(cursor),
            )
            return Page(parsed.data, parsed.next_cursor)

        return Paginated(fetch, limit=limit, page_size=page_size)


class Resolutions(_Accessor):
    """sk.resolutions(venue=..., market_id=[...], created_since=...) lists
    resolution events, of up to 100 markets when market_id is given.
    resolved_after and resolved_before keep the events whose resolved_at is
    at or after the one and before the other. sort is venue (the default) or
    resolved_at; order is asc (the default) or desc."""

    def __call__(
        self,
        *,
        venue: str | None = None,
        market_id: list[str] | None = None,
        created_since: dt.datetime | None = None,
        resolved_after: dt.datetime | None = None,
        resolved_before: dt.datetime | None = None,
        sort: str | None = None,
        order: str | None = None,
        limit: int | None = None,
        page_size: int | None = None,
    ) -> Paginated[Resolution]:
        sort_, order_ = _enum(ListResolutionsSort, sort), _enum(ListResolutionsOrder, order)

        def fetch(cursor: str | None, size: int) -> Page[Resolution]:
            parsed = self._sk._call(
                list_resolutions,
                venue=_opt(venue),
                market_id=_opt(market_id),
                created_since=_opt(_utc(created_since)),
                resolved_after=_opt(_utc(resolved_after)),
                resolved_before=_opt(_utc(resolved_before)),
                sort=sort_,
                order=order_,
                limit=size,
                cursor=_opt(cursor),
            )
            return Page(parsed.data, parsed.next_cursor)

        return Paginated(fetch, limit=limit, page_size=page_size)


class Fees(_Accessor):
    """sk.fees(venue=...) lists the fee schedule rows."""

    def __call__(self, *, venue: str | None = None, limit: int | None = None, page_size: int | None = None) -> Paginated[Fee]:
        def fetch(cursor: str | None, size: int) -> Page[Fee]:
            parsed = self._sk._call(list_fees, venue=_opt(venue), limit=size, cursor=_opt(cursor))
            return Page(parsed.data, parsed.next_cursor)

        return Paginated(fetch, limit=limit, page_size=page_size)


class Venues(_Accessor):
    """sk.venues() lists the venues with their rights and flags."""

    def __call__(self) -> list[Venue]:
        return list(self._sk._call(list_venues).data)


class Downloads(_Accessor):
    """The History snapshot and the monthly deltas, file by file, with an API
    key on the Builder or Pro plan (a History purchase downloads from the
    dashboard):

    - sk.download.bundles() lists the bundles the account may download, each
      with its files' paths, sizes and sha256 (GET /v1/bundles);
    - sk.download.url(bundle, path) is a file's link, valid for an hour and
      logged against the account (POST /v1/downloads/{bundle}/url);
    - sk.download.file(bundle, path, dest) fetches that link to dest,
      resuming a partial download and checking the sha256;
    - sk.download.bundle(bundle, folder) does that for every file of the
      bundle, skipping the ones already there, then checks the folder
      against its CHECKSUMS.sha256;
    - sk.download(url, dest, sha256=...) fetches a link already in hand, such
      as one the dashboard gave, and sk.download.verify(folder) checks a
      folder.

    A link carries no key: files are fetched with a plain HTTP client (client=
    to pass one), so the file host never sees the API key. A key on Free or
    History is a ForbiddenPlanError naming builder."""

    def __call__(self, url: str, dest: str | os.PathLike[str], *, sha256: str | None = None, on_progress: Callable[[int, int | None], None] | None = None):
        # A plain client: the file host must not see the API key.
        return download_file(url, dest, sha256=sha256, on_progress=on_progress)

    def bundles(self) -> list[Bundle]:
        return list(self._sk._call(list_bundles).bundles)

    def url(self, bundle: str, path: str) -> DownloadURL:
        return self._sk._call(post_download_url, bundle, body=DownloadURLRequest(path=path))

    def file(
        self,
        bundle: str,
        path: str,
        dest: str | os.PathLike[str],
        *,
        sha256: str | None = None,
        client: httpx.Client | None = None,
        on_progress: Callable[[int, int | None], None] | None = None,
    ) -> Path:
        """Fetch one file of a bundle to dest. sha256 is the bundle's listing's
        when not given (one more call). A dest already holding it is kept, and
        no link is asked for."""
        if sha256 is None:
            sha256 = self._find(bundle, path).sha256
        target = Path(dest)
        if target.exists() and _sha256_of(target) == sha256.lower():
            return target
        return download_file(self.url(bundle, path).url, target, sha256=sha256, client=client, on_progress=on_progress)

    def bundle(
        self,
        bundle: str,
        folder: str | os.PathLike[str],
        *,
        client: httpx.Client | None = None,
        on_progress: Callable[[str, int, int | None], None] | None = None,
    ) -> Path:
        """Fetch every file of a bundle into folder, at its path there, then
        check the folder against the bundle's CHECKSUMS.sha256. A file already
        there with its sha256 is kept, and no link is asked for, so a bundle
        stopped halfway resumes. on_progress gets each file's path, the bytes
        written and its size."""
        root = Path(folder)
        found = self._bundle(bundle)
        for f in found.files:
            dest = (root / f.path).resolve()
            if not dest.is_relative_to(root.resolve()):
                raise SkewtapeError(f"{bundle} lists {f.path}, a path outside the folder")
            progress = None if on_progress is None else (lambda done, total, p=f.path: on_progress(p, done, total))
            self.file(bundle, f.path, dest, sha256=f.sha256, client=client, on_progress=progress)
        verify_checksums(root)
        return root

    def verify(self, folder: str | os.PathLike[str]):
        return verify_checksums(folder)

    def _bundle(self, bundle: str) -> Bundle:
        for b in self.bundles():
            if b.id == bundle:
                return b
        raise NotFoundError(f"{bundle} is not among the bundles this account may download", status=404)

    def _find(self, bundle: str, path: str):
        for f in self._bundle(bundle).files:
            if f.path == path:
                return f
        raise NotFoundError(f"{bundle} lists no file {path}", status=404)


class Backtests(_Accessor):
    """sk.backtest(trades, as_of=...) replays trades the caller supplies and
    gives their fee-aware P&L (skewtape.backtest.run_backtest, which this
    feeds). It is arithmetic on history: it forecasts nothing, suggests no
    trade and optimises nothing.

    What it reads, unless passed in: the fee rows of the trades' venues; their
    markets (fee_category and outcomes), and those markets' resolution
    events, a request per 100 markets; and, with history fills (the default,
    Builder and Pro) or candles (candle_res, 1h by default: any size on
    Builder and Pro, Polymarket 1d only on Free and History), the window of
    lookback (a day by default)
    up to each trade without a price, and up to as_of for a market whose
    resolutions do not settle it by then, per market. A candle window starts
    a candle earlier, since a candle prices a time once it has ended. A
    backtest whose trades have prices and whose markets are settled reads no
    history. A window with no row at or before a trade's time is a
    BacktestError price_missing: widen lookback or give the price."""

    def __call__(
        self,
        trades: Any,
        *,
        as_of: dt.datetime | None = None,
        history: str = "fills",
        candle_res: str = "1h",
        lookback: dt.timedelta = dt.timedelta(days=1),
        void_payout: Any = None,
        on_missing_fee: str = "error",
        fees: Any = None,
        markets: Any = None,
        resolutions: Any = None,
        fills: Any = None,
        candles: Any = None,
    ) -> BacktestResult:
        if history not in ("fills", "candles", "none"):
            raise ConfigurationError(f"history is fills, candles or none, not {history!r}")
        if candle_res not in ("1m", "1h", "1d"):
            raise ConfigurationError(f"candle_res is 1m, 1h or 1d, not {candle_res!r}")
        parsed = [Trade.of(t) for t in trades]
        when = _utc_now() if as_of is None else _as_time(as_of)
        by_venue: dict[str, list[str]] = {}
        for t in parsed:
            ids = by_venue.setdefault(t.venue, [])
            if t.market_id not in ids:
                ids.append(t.market_id)
        if fees is None:
            fees = [row for venue in by_venue for row in self._sk.fees(venue=venue)]
        if markets is None:
            markets = []
            for venue, ids in by_venue.items():
                for start in range(0, len(ids), 100):
                    markets.extend(self._sk.markets(venue=venue, market_id=ids[start : start + 100]))
        if resolutions is None:
            resolutions = []
            for venue, ids in by_venue.items():
                for start in range(0, len(ids), 100):
                    resolutions.extend(self._sk.resolutions(venue=venue, market_id=ids[start : start + 100], page_size=1000))
        else:
            # Read once: a generator would be empty after the first market,
            # and a Paginated would fetch again for each.
            resolutions = list(resolutions)
        by_market: dict[tuple[Any, Any], list[Any]] = {}
        for r in resolutions:
            by_market.setdefault((_field(r, "venue"), _field(r, "market_id")), []).append(r)
        if history != "none" and (fills if history == "fills" else candles) is None:
            rows: list[Any] = []
            bucket = dt.timedelta(seconds=CANDLE_SECONDS[candle_res]) if history == "candles" else dt.timedelta(0)
            for venue, ids in by_venue.items():
                for market_id in ids:
                    times = [_utc(t.ts) if isinstance(t.ts, dt.datetime) else dt.datetime.fromisoformat(str(t.ts).replace("Z", "+00:00")) for t in parsed if t.venue == venue and t.market_id == market_id and t.price is None and t.notional_raw is None]
                    if not settled_at(by_market.get((venue, market_id), []), when):
                        times.append(when)
                    for since, until in _windows(times, lookback + bucket):
                        if history == "fills":
                            rows.extend(self._sk.fills(venue=venue, market_id=market_id, since=since, until=until))
                        else:
                            rows.extend(self._sk.candles(res=candle_res, venue=venue, market_id=market_id, since=since, until=until))
            if history == "fills":
                fills = rows
            else:
                candles = rows
        return run_backtest(
            parsed,
            as_of=when,
            fees=fees,
            markets=markets,
            resolutions=resolutions,
            fills=fills or (),
            candles=candles or (),
            prefer="candles" if history == "candles" else "fills",
            void_payout=void_payout,
            on_missing_fee=on_missing_fee,
        )


def _as_time(value: Any) -> dt.datetime:
    """as_of as the backtest reads it: a datetime (UTC when naive) or an ISO
    8601 string."""
    if isinstance(value, dt.datetime):
        return _utc(value)  # type: ignore[return-value]
    if isinstance(value, str):
        return _utc(dt.datetime.fromisoformat(value.replace("Z", "+00:00")))  # type: ignore[return-value]
    raise ConfigurationError(f"as_of is a datetime or an ISO 8601 string, not {value!r}")


def _field(row: Any, key: str) -> Any:
    return row.get(key) if isinstance(row, dict) else getattr(row, key, None)


def _windows(times: list[dt.datetime], lookback: dt.timedelta) -> list[tuple[dt.datetime, dt.datetime]]:
    """The windows [t - lookback, t + 1 microsecond) up to each time, as the
    API's exclusive to reads them (a row at t itself is in), overlapping
    ones merged."""
    tick = dt.timedelta(microseconds=1)
    spans = sorted((_utc(t) - lookback, _utc(t) + tick) for t in times)  # type: ignore[operator]
    merged: list[tuple[dt.datetime, dt.datetime]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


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
        self._api_key = key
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
        self.quote = Quote(self)
        self.backtest = Backtests(self)
        # sk.route and sk.geoblock work without the API: neither sends the key.
        self.geoblock = geoblock

    route = staticmethod(route)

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
            # The TypeScript client's rule: a 429 that says rate_limited, or says
            # nothing (a proxy's); a 429 with any other code is raised at once.
            if isinstance(err, RateLimitError) and err.code in (None, "rate_limited") and attempt < self.max_retries:
                attempt += 1
                self._sleep(1.0 if err.retry_after is None else err.retry_after)
                continue
            raise err

    def _parse(self, op: Any, response: httpx.Response) -> Any:
        """The generated parser over a 2xx; a body it cannot read (a field
        this version needs is missing, or has another type) is a
        SkewtapeError with the request id, not a bare ValueError or KeyError.
        An enum value this version does not name is no such body: it is kept
        as it was sent."""
        request_id = response.headers.get("X-Request-Id")
        try:
            parsed = op._parse_response(client=self._client, response=response)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise SkewtapeError(f"a response this client version cannot read ({exc}); update skewtape", status=response.status_code, request_id=request_id) from exc
        if parsed is None:
            raise SkewtapeError(f"HTTP {response.status_code} with no body the client knows", status=response.status_code, request_id=request_id)
        return parsed

    def stream(
        self,
        topics: list[str],
        *,
        venues: list[str] | None = None,
        markets: list[dict[str, str]] | None = None,
        events: list[str] | None = None,
        resume_from: int | None = None,
        max_reconnects: int | None = None,
    ) -> Stream:
        """sk.stream(topics=[...]) is the live feed (Builder and Pro), an
        iterator of the server's messages that reconnects by itself: it
        resumes from the last seq it yielded, so nothing is missed or sent
        twice, and drops a trade it already yielded. venues, markets ({"venue",
        "market_id"} each) and events filter as the feed's subscribe does;
        resume_from starts from a seq kept earlier. max_reconnects bounds the
        failed connections in a row (None: no bound). Needs the websockets
        package: pip install "skewtape[stream]"."""
        return Stream(
            url=feed_url(self.base_url),
            api_key=self._api_key,
            user_agent=f"skewtape-python/{__version__}",
            topics=topics,
            venues=venues,
            markets=markets,
            events=events,
            resume_from=resume_from,
            max_reconnects=max_reconnects,
            # The default sleep lets close() end a wait at once; a sleep
            # given to the client (tests) is used as it is.
            sleep=None if self._sleep is time.sleep else self._sleep,
        )

    def kalshi(self, **options: Any) -> Kalshi:
        """sk.kalshi() is the optional live Kalshi client, under the user's
        own Kalshi membership (access_key= and private_key= sign its calls;
        without them they are public requests). It calls Kalshi's host from
        this machine and shares nothing with this client, not the API key:
        Skewtape's Kalshi data ships from sk.markets, sk.fills, sk.candles and
        sk.resolutions, under the Kalshi data licence; this is a reading of the
        live venue beside it."""
        return Kalshi(**options)

    def close(self) -> None:
        self._client.get_httpx_client().close()
        self.quote.close()

    def __enter__(self) -> Skewtape:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


Client = Skewtape

__all__ = ["DEFAULT_BASE_URL", "ENV_API_KEY", "Client", "Page", "Paginated", "Skewtape", "active_members"]
_ = Unset
