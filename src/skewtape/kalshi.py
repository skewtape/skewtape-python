"""sk.kalshi(): the optional live Kalshi client, under the user's own Kalshi
membership (ARCHITECTURE 12, story E3; ADR-0022).

It calls Kalshi's Trade API (/trade-api/v2) from the user's machine, read
only: markets, one market, trades, the orderbook and candlesticks. It writes
nothing to disk and its calls never go to a Skewtape host. It is not how
Skewtape delivers Kalshi data: markets, fills, candles and resolutions ship
from the API and the bundles under the Kalshi data licence; this client is a
reading of the live venue beside them.

A key is optional and comes from the arguments only (access_key= and
private_key=, the user's own, from wherever the user keeps it); no
environment variable is read. With one (the key id and the PEM private key,
Ed25519 or RSA) every request carries the headers Kalshi's docs ask for, the
timestamp in milliseconds, the method and the path signed, which puts the
calls under the account's own rate-limit tier; the signing needs the
cryptography package (pip install 'skewtape[kalshi]'). Without one the calls
are public requests.
A 429 is retried with an exponential backoff (Kalshi sends no Retry-After);
any other error is a KalshiError with Kalshi's code and message.

Prices come back as Kalshi sends them, as dollar strings, and counts as
fixed-point strings. Every row keeps the whole JSON object in .raw for the
fields not named here. Kalshi serves older trades and settled markets from
its /historical routes, past a cutoff that moves; this client does not call
them, so rows before the cutoff are not here: the history is Skewtape's
(sk.fills, sk.markets).
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from .errors import ConfigurationError, SkewtapeError, retry_after_seconds
from .paginated import Page, Paginated
from .version import __version__

DEFAULT_KALSHI_BASE_URL = "https://external-api.kalshi.com/trade-api/v2"
"""The production Trade API host Kalshi's docs prefer (api.elections.kalshi.com
stays supported; pass base_url= for it or for the demo host)."""
KALSHI_VENUES = frozenset({"kalshi"})
"""The matched-event member venues whose market_id is a Kalshi ticker."""
PERIODS = {"1m": 1, "1h": 60, "1d": 1440}
"""Candlestick sizes, as sk.candles names them, to Kalshi's period_interval
minutes."""


class KalshiError(SkewtapeError):
    """An error from Kalshi's API. .status is the HTTP status, .code and
    .message what Kalshi sent ({"error": {"code", "message", "details"}}, or
    the flat {"code", "message", "details"} its docs' schema shows), .details
    the detail string when there is one (an authentication error says why
    there)."""

    def __init__(self, message: str, *, status: int | None = None, code: str | None = None, details: str | None = None, retry_after: float | None = None):
        super().__init__(message, status=status, code=code, retry_after=retry_after)
        self.details = details


def kalshi_error(status: int, headers: Mapping[str, str], content: bytes) -> KalshiError:
    """The KalshiError for a non-2xx response, from either error shape."""
    body: dict[str, Any] = {}
    try:
        parsed = json.loads(content or b"{}")
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        body = parsed["error"] if isinstance(parsed.get("error"), dict) else parsed
    code = _str(body.get("code"))
    message = _str(body.get("message")) or f"Kalshi HTTP {status}" + (f" {code}" if code else "")
    return KalshiError(message, status=status, code=code, details=_str(body.get("details")), retry_after=retry_after_seconds(headers))


def _str(v: Any) -> str | None:
    return v if isinstance(v, str) else None


def _time(v: Any) -> dt.datetime | None:
    """A Kalshi RFC 3339 time as an aware datetime, None when absent or odd."""
    if not isinstance(v, str) or not v:
        return None
    try:
        return dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None


def _unix(v: dt.datetime | int | float | None) -> int | None:
    """A moment as Kalshi's Unix seconds; a naive datetime is read as UTC."""
    if v is None:
        return None
    if isinstance(v, dt.datetime):
        if v.tzinfo is None:
            v = v.replace(tzinfo=dt.timezone.utc)
        return int(v.timestamp())
    return int(v)


def _q(segment: str) -> str:
    return quote(segment, safe="")


def series_ticker_of(ticker: str) -> str:
    """The series ticker a Kalshi market ticker starts with: KXSAMPLE for
    KXSAMPLE-26NOV05-A. Every market ticker is its event
    ticker and an outcome, and every event ticker its series ticker and a
    date or a strike, so the first segment is the series (true of every
    market in tape's Kalshi recordings, test/fixtures/kalshi); candlesticks()
    takes series_ticker= when a market does not follow the pattern."""
    return ticker.split("-", 1)[0]


@dataclass(frozen=True)
class KalshiMarket:
    """One Kalshi market, as GET /markets lists it. series_ticker is derived
    from the ticker (series_ticker_of); the other fields are Kalshi's, None
    when the row lacks one; raw is the whole row."""

    ticker: str
    event_ticker: str | None
    series_ticker: str
    market_type: str | None
    title: str | None
    yes_sub_title: str | None
    no_sub_title: str | None
    status: str | None
    result: str | None
    open_time: dt.datetime | None
    close_time: dt.datetime | None
    expiration_time: dt.datetime | None
    yes_bid_dollars: str | None
    yes_ask_dollars: str | None
    no_bid_dollars: str | None
    no_ask_dollars: str | None
    last_price_dollars: str | None
    volume_fp: str | None
    volume_24h_fp: str | None
    open_interest_fp: str | None
    raw: dict[str, Any] = field(repr=False, compare=False)

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> KalshiMarket:
        ticker = _str(raw.get("ticker")) or ""
        return cls(
            ticker=ticker,
            event_ticker=_str(raw.get("event_ticker")),
            series_ticker=series_ticker_of(ticker),
            market_type=_str(raw.get("market_type")),
            title=_str(raw.get("title")),
            yes_sub_title=_str(raw.get("yes_sub_title")),
            no_sub_title=_str(raw.get("no_sub_title")),
            status=_str(raw.get("status")),
            result=_str(raw.get("result")),
            open_time=_time(raw.get("open_time")),
            close_time=_time(raw.get("close_time")),
            expiration_time=_time(raw.get("expiration_time")),
            yes_bid_dollars=_str(raw.get("yes_bid_dollars")),
            yes_ask_dollars=_str(raw.get("yes_ask_dollars")),
            no_bid_dollars=_str(raw.get("no_bid_dollars")),
            no_ask_dollars=_str(raw.get("no_ask_dollars")),
            last_price_dollars=_str(raw.get("last_price_dollars")),
            volume_fp=_str(raw.get("volume_fp")),
            volume_24h_fp=_str(raw.get("volume_24h_fp")),
            open_interest_fp=_str(raw.get("open_interest_fp")),
            raw=raw,
        )


@dataclass(frozen=True)
class KalshiTrade:
    """One public trade, as GET /markets/trades lists it: the taker's outcome
    side and book side, both prices, the count."""

    trade_id: str
    ticker: str | None
    created_time: dt.datetime | None
    count_fp: str | None
    yes_price_dollars: str | None
    no_price_dollars: str | None
    taker_outcome_side: str | None
    taker_book_side: str | None
    is_block_trade: bool
    raw: dict[str, Any] = field(repr=False, compare=False)

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> KalshiTrade:
        return cls(
            trade_id=_str(raw.get("trade_id")) or "",
            ticker=_str(raw.get("ticker")),
            created_time=_time(raw.get("created_time")),
            count_fp=_str(raw.get("count_fp")),
            yes_price_dollars=_str(raw.get("yes_price_dollars")),
            no_price_dollars=_str(raw.get("no_price_dollars")),
            taker_outcome_side=_str(raw.get("taker_outcome_side")),
            taker_book_side=_str(raw.get("taker_book_side")),
            is_block_trade=raw.get("is_block_trade") is True,
            raw=raw,
        )


@dataclass(frozen=True)
class KalshiLevel:
    """One orderbook level: the price in dollars and the contracts at it."""

    price_dollars: str
    count_fp: str


@dataclass(frozen=True)
class KalshiOrderbook:
    """The resting bids of one market, as GET /markets/{ticker}/orderbook
    returns them: yes bids and no bids, each ascending by price, so the best
    bid of a side is its last level (a no bid at p is a yes ask at 1 - p).
    Kalshi returns no asks and no order counts. A market with no book comes
    back with two empty sides."""

    ticker: str
    yes: list[KalshiLevel]
    no: list[KalshiLevel]
    raw: dict[str, Any] = field(repr=False, compare=False)

    @property
    def best_yes_bid(self) -> KalshiLevel | None:
        return self.yes[-1] if self.yes else None

    @property
    def best_no_bid(self) -> KalshiLevel | None:
        return self.no[-1] if self.no else None

    @classmethod
    def from_raw(cls, ticker: str, raw: dict[str, Any]) -> KalshiOrderbook:
        """The book from Kalshi's reply. A reply without an orderbook_fp object
        is a shape this client does not know and raises KalshiError, so it is
        never read as an empty book; an empty or null side is an empty side."""
        book = raw.get("orderbook_fp") if isinstance(raw, dict) else None
        if not isinstance(book, dict):
            raise KalshiError(f"Kalshi's orderbook reply for {ticker} has no orderbook_fp object: a shape this client does not know", status=200)
        return cls(ticker=ticker, yes=_levels(book.get("yes_dollars")), no=_levels(book.get("no_dollars")), raw=raw)


def _levels(rows: Any) -> list[KalshiLevel]:
    out: list[KalshiLevel] = []
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, list) and len(row) == 2 and all(isinstance(x, str) for x in row):
            out.append(KalshiLevel(price_dollars=row[0], count_fp=row[1]))
    return out


@dataclass(frozen=True)
class KalshiOHLC:
    """Open, high, low and close in dollars, None where the period had none."""

    open_dollars: str | None
    high_dollars: str | None
    low_dollars: str | None
    close_dollars: str | None

    @classmethod
    def from_raw(cls, raw: Any) -> KalshiOHLC:
        r = raw if isinstance(raw, dict) else {}
        return cls(_str(r.get("open_dollars")), _str(r.get("high_dollars")), _str(r.get("low_dollars")), _str(r.get("close_dollars")))


@dataclass(frozen=True)
class KalshiCandlestick:
    """One candlestick: the period it ends (end_period_ts, inclusive; None,
    with start_period, when Kalshi sends no end) and its length in minutes;
    the trade price's open, high, low and close (None in a period with no
    trade), its volume and open interest, and the yes bid and yes ask
    distributions."""

    end_period: dt.datetime | None
    period_minutes: int
    price: KalshiOHLC
    yes_bid: KalshiOHLC
    yes_ask: KalshiOHLC
    volume_fp: str | None
    open_interest_fp: str | None
    raw: dict[str, Any] = field(repr=False, compare=False)

    @property
    def start_period(self) -> dt.datetime | None:
        return None if self.end_period is None else self.end_period - dt.timedelta(minutes=self.period_minutes)

    @classmethod
    def from_raw(cls, raw: dict[str, Any], period_minutes: int) -> KalshiCandlestick:
        end = raw.get("end_period_ts")
        end_ts = int(end) if isinstance(end, (int, float)) and not isinstance(end, bool) else None
        return cls(
            end_period=None if end_ts is None else dt.datetime.fromtimestamp(end_ts, tz=dt.timezone.utc),
            period_minutes=period_minutes,
            price=KalshiOHLC.from_raw(raw.get("price")),
            yes_bid=KalshiOHLC.from_raw(raw.get("yes_bid")),
            yes_ask=KalshiOHLC.from_raw(raw.get("yes_ask")),
            volume_fp=_str(raw.get("volume_fp")),
            open_interest_fp=_str(raw.get("open_interest_fp")),
            raw=raw,
        )


class _Signer:
    """Signs a request as Kalshi's docs say: the timestamp in milliseconds,
    the method and the path (from /trade-api/v2, no query string), with
    Ed25519 or RSA-PSS SHA-256 (MGF1 SHA-256, the salt the digest's length),
    base64, in KALSHI-ACCESS-KEY, KALSHI-ACCESS-SIGNATURE and
    KALSHI-ACCESS-TIMESTAMP."""

    def __init__(self, access_key: str, private_key: str | bytes):
        try:
            from cryptography.exceptions import UnsupportedAlgorithm
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa
        except ImportError as exc:
            raise ConfigurationError("signing Kalshi requests needs the cryptography package: pip install 'skewtape[kalshi]'") from exc
        pem = private_key.encode() if isinstance(private_key, str) else private_key
        try:
            key = serialization.load_pem_private_key(pem, password=None)
        except (ValueError, TypeError, UnsupportedAlgorithm) as exc:
            raise ConfigurationError(f"the Kalshi private key is not a PEM private key: {exc}") from exc
        self._sign: Callable[[bytes], bytes]
        if isinstance(key, ed25519.Ed25519PrivateKey):
            self._sign = key.sign
        elif isinstance(key, rsa.RSAPrivateKey):
            pss = padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH)
            self._sign = lambda message: key.sign(message, pss, hashes.SHA256())
        else:
            raise ConfigurationError(f"the Kalshi private key is {type(key).__name__}; Kalshi keys are Ed25519 or RSA")
        self.access_key = access_key

    def headers(self, method: str, path: str, timestamp_ms: int) -> dict[str, str]:
        signature = self._sign(f"{timestamp_ms}{method}{path}".encode())
        return {
            "KALSHI-ACCESS-KEY": self.access_key,
            "KALSHI-ACCESS-SIGNATURE": base64.b64encode(signature).decode(),
            "KALSHI-ACCESS-TIMESTAMP": str(timestamp_ms),
        }


def _member_fields(member: Any) -> tuple[str | None, str | None, str | None]:
    """venue, market_id and status of a matched-event member, whether it is
    the generated MatchedEventMember or a plain dict."""
    if isinstance(member, Mapping):
        venue, market_id, status = member.get("venue"), member.get("market_id"), member.get("status")
    else:
        venue, market_id, status = getattr(member, "venue", None), getattr(member, "market_id", None), getattr(member, "status", None)
    status = getattr(status, "value", status)
    return _str(venue), _str(market_id), _str(status)


def kalshi_tickers(event: Any, *, include_inactive: bool = False) -> list[str]:
    """The Kalshi tickers of a matched event: the market_id of its members on
    kalshi (the ticker is the id), active ones unless include_inactive,
    in member order, each once."""
    members = event.get("members") if isinstance(event, Mapping) else getattr(event, "members", None)
    out: list[str] = []
    for member in members or []:
        venue, market_id, status = _member_fields(member)
        if venue in KALSHI_VENUES and market_id and (include_inactive or status == "active") and market_id not in out:
            out.append(market_id)
    return out


class Kalshi:
    """The live Kalshi client. Build it as sk.kalshi(...) or on its own:

        kalshi = sk.kalshi()                       # public requests
        kalshi = sk.kalshi(access_key=key_id, private_key=pem)  # the user's own key
        for market in kalshi.markets(status="open", series_ticker="KXSAMPLE"):
            ...

    The key id and the private key come from the arguments only, never from
    the environment, and one without the other is refused. max_retries is
    how many times a 429 is retried, with a backoff of 0.5, 1 and 2 seconds
    (Retry-After when Kalshi sends one). httpx_client, sleep and clock are
    for tests."""

    def __init__(
        self,
        *,
        access_key: str | None = None,
        private_key: str | bytes | None = None,
        base_url: str = DEFAULT_KALSHI_BASE_URL,
        timeout: float = 30.0,
        max_retries: int = 3,
        httpx_client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
    ):
        access_key = access_key or None
        private_key = private_key or None
        if (access_key is None) != (private_key is None):
            raise ConfigurationError("a Kalshi key is the key id and the private key together: pass access_key and private_key")
        if max_retries < 0:
            raise ConfigurationError("max_retries must not be negative")
        self.base_url = base_url.rstrip("/")
        self._path_prefix = urlsplit(self.base_url).path
        self._signer = _Signer(access_key, private_key) if access_key is not None and private_key is not None else None
        self.max_retries = max_retries
        self._sleep = sleep
        self._clock = clock
        self._http = httpx_client if httpx_client is not None else httpx.Client(timeout=httpx.Timeout(timeout))
        self._headers = {"Accept": "application/json", "User-Agent": f"skewtape-python/{__version__}"}

    @property
    def authenticated(self) -> bool:
        """Whether the calls are signed with a key."""
        return self._signer is not None

    def _get(self, path: str, params: Mapping[str, Any] | None = None) -> Any:
        query = {k: v for k, v in (params or {}).items() if v is not None}
        url = self.base_url + path
        attempt = 0
        while True:
            headers = dict(self._headers)
            if self._signer is not None:
                headers.update(self._signer.headers("GET", self._path_prefix + path, int(self._clock() * 1000)))
            response = self._http.get(url, params=query, headers=headers)
            if response.status_code == 429 and attempt < self.max_retries:
                wait = retry_after_seconds(response.headers)
                self._sleep(wait if wait is not None else 0.5 * 2**attempt)
                attempt += 1
                continue
            if 200 <= response.status_code < 300:
                try:
                    return response.json()
                except ValueError as exc:
                    raise KalshiError("Kalshi sent a body that is not JSON", status=response.status_code) from exc
            raise kalshi_error(response.status_code, response.headers, response.content)

    def markets(
        self,
        *,
        status: str | None = None,
        series_ticker: str | None = None,
        event_ticker: str | None = None,
        tickers: Iterable[str] | None = None,
        multivariate: bool | None = False,
        limit: int | None = None,
        page_size: int | None = None,
    ) -> Paginated[KalshiMarket]:
        """GET /markets: by status (open, closed, settled, unopened), series,
        event or tickers (a list in one request). multivariate False (the
        default) leaves the multivariate collections out, as the Skewtape data
        does (mve_filter=exclude); True lists only them; None lists both.
        limit is the most markets returned (None: every one) and page_size
        how many one request asks for, as for every list (skewtape.paginated).
        Settled markets past Kalshi's historical cutoff are not listed here;
        sk.markets has them."""
        joined = ",".join(tickers) if tickers else None
        mve = None if multivariate is None else ("only" if multivariate else "exclude")

        def fetch(cursor: str | None, size: int) -> Page[KalshiMarket]:
            body = self._get(
                "/markets",
                {"limit": size, "cursor": cursor, "status": status, "series_ticker": series_ticker, "event_ticker": event_ticker, "tickers": joined, "mve_filter": mve},
            )
            rows = body.get("markets") if isinstance(body, dict) else None
            return Page([KalshiMarket.from_raw(m) for m in rows or [] if isinstance(m, dict)], (body.get("cursor") or None) if isinstance(body, dict) else None)

        return Paginated(fetch, limit=limit, page_size=page_size)

    def market(self, ticker: str) -> KalshiMarket:
        """GET /markets/{ticker}: one market."""
        body = self._get(f"/markets/{_q(ticker)}")
        raw = body.get("market") if isinstance(body, dict) else None
        if not isinstance(raw, dict):
            raise KalshiError(f"Kalshi sent no market for {ticker}", status=200)
        return KalshiMarket.from_raw(raw)

    def trades(
        self,
        *,
        ticker: str | None = None,
        since: dt.datetime | int | float | None = None,
        until: dt.datetime | int | float | None = None,
        limit: int | None = None,
        block_trades: bool | None = None,
        page_size: int | None = None,
    ) -> Paginated[KalshiTrade]:
        """GET /markets/trades: public trades of one market or of all, from
        since to until (Unix seconds or datetimes), in Kalshi's order (newest
        first); block_trades True keeps block trades only, False leaves them
        out, None keeps all. limit is the most trades returned (None: every
        one) and page_size how many one request asks for, as for every list
        (skewtape.paginated). Trades older than Kalshi's historical cutoff
        are not here; sk.fills has them."""
        params = {"ticker": ticker, "min_ts": _unix(since), "max_ts": _unix(until)}
        if block_trades is not None:
            params["is_block_trade"] = "true" if block_trades else "false"

        def fetch(cursor: str | None, size: int) -> Page[KalshiTrade]:
            body = self._get("/markets/trades", {**params, "limit": size, "cursor": cursor})
            rows = body.get("trades") if isinstance(body, dict) else None
            return Page([KalshiTrade.from_raw(t) for t in rows or [] if isinstance(t, dict)], (body.get("cursor") or None) if isinstance(body, dict) else None)

        return Paginated(fetch, limit=limit, page_size=page_size)

    def orderbook(self, ticker: str, *, depth: int | None = None) -> KalshiOrderbook:
        """GET /markets/{ticker}/orderbook: the resting bids of one market,
        every level or the best depth levels of each side (1 to 100)."""
        body = self._get(f"/markets/{_q(ticker)}/orderbook", {"depth": depth})
        return KalshiOrderbook.from_raw(ticker, body if isinstance(body, dict) else {})  # raises on an unknown shape

    def candlesticks(
        self,
        ticker: str,
        *,
        since: dt.datetime | int | float,
        until: dt.datetime | int | float | None = None,
        period: str | int = "1h",
        series_ticker: str | None = None,
    ) -> list[KalshiCandlestick]:
        """GET /series/{series}/markets/{ticker}/candlesticks: the sticks of one
        size (1m, 1h or 1d, as sk.candles names them, or Kalshi's 1, 60 or
        1440 minutes) ending from since to until (now by default). Kalshi
        serves at most 5,000 periods a request and a 1d stick is a New York
        day. The series is derived from the ticker unless series_ticker says
        otherwise."""
        minutes = PERIODS.get(period) if isinstance(period, str) else period
        if minutes not in (1, 60, 1440):
            raise ConfigurationError(f"period is 1m, 1h or 1d (or 1, 60 or 1440 minutes), not {period!r}")
        series = series_ticker or series_ticker_of(ticker)
        body = self._get(
            f"/series/{_q(series)}/markets/{_q(ticker)}/candlesticks",
            {"start_ts": _unix(since), "end_ts": _unix(until if until is not None else self._clock()), "period_interval": minutes},
        )
        rows = body.get("candlesticks") if isinstance(body, dict) else None
        return [KalshiCandlestick.from_raw(s, minutes) for s in rows or [] if isinstance(s, dict)]

    def tickers(self, event: Any, *, include_inactive: bool = False) -> list[str]:
        """The Kalshi tickers of a Skewtape matched event (sk.events.get):
        the market_id of its kalshi members (the ticker is the id), active
        ones unless include_inactive."""
        return kalshi_tickers(event, include_inactive=include_inactive)

    def markets_for(self, event: Any, *, include_inactive: bool = False) -> list[KalshiMarket]:
        """The live Kalshi markets of a matched event, one request
        (GET /markets?tickers=), in the members' order; an empty list for an
        event with no Kalshi member."""
        wanted = self.tickers(event, include_inactive=include_inactive)
        if not wanted:
            return []
        by_ticker = {m.ticker: m for m in self.markets(tickers=wanted)}
        return [by_ticker[t] for t in wanted if t in by_ticker]

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> Kalshi:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


__all__ = [
    "DEFAULT_KALSHI_BASE_URL",
    "KALSHI_VENUES",
    "PERIODS",
    "Kalshi",
    "KalshiCandlestick",
    "KalshiError",
    "KalshiLevel",
    "KalshiMarket",
    "KalshiOHLC",
    "KalshiOrderbook",
    "KalshiTrade",
    "kalshi_error",
    "kalshi_tickers",
    "series_ticker_of",
]
