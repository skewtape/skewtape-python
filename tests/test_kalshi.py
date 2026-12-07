"""sk.kalshi(), the optional live Kalshi client, on hand-built fixtures in
the shape of Kalshi's API (sdk/testdata-kalshi, scripts/sdk-kalshi-fixtures.py): every route, the paging, the 429 backoff, both error
shapes, the signing, the join helpers, and the two guarantees E8-T3 asks for:
no request to any Skewtape host, and nothing written to disk."""

from __future__ import annotations

import base64
import builtins
import datetime as dt
import io
import os
import pathlib
import shutil
import sys
import tempfile
from typing import Any

import httpx
import pytest

import skewtape
from conftest import KALSHI_PREFIX, KalshiMock, golden
from skewtape.kalshi import kalshi_error

NOW = 1794427260.0  # 2026-11-11T20:01:00Z, just after the fixtures' candle window
UTC = dt.timezone.utc


def client(api: KalshiMock, sleeps: list[float] | None = None, **kw: Any) -> skewtape.Kalshi:
    return skewtape.Kalshi(
        httpx_client=httpx.Client(transport=api.transport()),
        sleep=(sleeps if sleeps is not None else []).append,
        clock=lambda: NOW,
        **kw,
    )


def every_call(k: skewtape.Kalshi) -> None:
    """Every route the client has, once."""
    list(k.markets(status="open"))
    k.market("KXSAMPLE-26NOV05-A")
    list(k.trades(ticker="KXSAMPLE-26NOV05-A", since=dt.datetime(2026, 11, 11, 18, tzinfo=UTC)))
    k.orderbook("KXSAMPLE-26NOV05-A", depth=10)
    k.candlesticks("KXSAMPLE-26NOV05-A", period="1m", since=1794420000, until=1794427200)
    k.markets_for(golden("matched_event"))


def test_markets_page_through_the_cursor_and_read_one(kalshi_api: KalshiMock) -> None:
    k = client(kalshi_api)
    markets = list(k.markets(status="open", page_size=3))
    want = [m["ticker"] for m in golden("kalshi/markets_page1")["markets"] + golden("kalshi/markets_page2")["markets"]]
    assert [m.ticker for m in markets] == want
    first, second = kalshi_api.requests
    assert first.url.path == KALSHI_PREFIX + "/markets"
    assert dict(first.url.params) == {"limit": "3", "status": "open", "mve_filter": "exclude"}
    assert second.url.params["cursor"] == golden("kalshi/markets_page1")["cursor"]
    m = markets[0]
    assert m.event_ticker == "KXSAMPLE-26NOV05"
    assert m.series_ticker == "KXSAMPLE"
    assert m.market_type == "binary" and m.status == "active" and m.result == ""
    assert m.open_time == dt.datetime(2026, 11, 1, 9, 1, tzinfo=UTC)
    assert m.close_time == dt.datetime(2026, 11, 20, 17, 0, tzinfo=UTC)
    assert m.title == "Sample outcome A" and m.yes_sub_title == "Outcome A" and m.no_sub_title == "Not outcome A"
    assert m.yes_ask_dollars == m.raw["yes_ask_dollars"] and m.volume_fp == m.raw["volume_fp"]
    assert m.raw["rules_primary"].startswith("If ")
    one = k.market(m.ticker)
    assert one == m
    assert kalshi_api.requests[-1].url.path == f"{KALSHI_PREFIX}/markets/{m.ticker}"
    pages = list(k.markets().pages())
    assert [p.next_cursor for p in pages] == [golden("kalshi/markets_page1")["cursor"], None]


def test_markets_filters_and_the_multivariate_switch(kalshi_api: KalshiMock) -> None:
    k = client(kalshi_api)
    k.markets(series_ticker="KXSAMPLE", event_ticker="KXSAMPLE-26NOV05", multivariate=None).first()
    q = kalshi_api.requests[-1].url.params
    assert q["series_ticker"] == "KXSAMPLE" and q["event_ticker"] == "KXSAMPLE-26NOV05"
    assert "mve_filter" not in q and "status" not in q
    k.markets(multivariate=True).first()
    assert kalshi_api.requests[-1].url.params["mve_filter"] == "only"


def test_trades_window_and_pages(kalshi_api: KalshiMock) -> None:
    k = client(kalshi_api)
    since = dt.datetime(2026, 11, 3, 10, 37, 24, tzinfo=UTC)
    trades = list(k.trades(ticker="KXSAMPLE-26NOV05-A", since=since, until=1793702300, block_trades=False, page_size=5))
    want = [t["trade_id"] for t in golden("kalshi/trades_page1")["trades"] + golden("kalshi/trades_page2")["trades"]]
    assert [t.trade_id for t in trades] == want
    q = kalshi_api.requests[0].url.params
    assert dict(q) == {"limit": "5", "ticker": "KXSAMPLE-26NOV05-A", "min_ts": "1793702244", "max_ts": "1793702300", "is_block_trade": "false"}
    assert kalshi_api.requests[1].url.params["cursor"] == golden("kalshi/trades_page1")["cursor"]
    t = trades[0]
    assert t.ticker == "KXSAMPLE-26NOV05-A" and t.taker_outcome_side == "yes" and t.taker_book_side == "bid"
    assert t.yes_price_dollars == "0.4400" and t.no_price_dollars == "0.5600" and t.count_fp == "1.00"
    assert t.created_time == dt.datetime(2026, 11, 3, 11, 37, 24, 638419, tzinfo=UTC)
    assert t.is_block_trade is False
    # A naive datetime is read as UTC; the all-markets stream takes no ticker.
    list(k.trades(since=dt.datetime(2026, 11, 3, 10, 37, 24)))
    q = kalshi_api.requests[-2].url.params
    assert q["min_ts"] == "1793702244" and "ticker" not in q and "max_ts" not in q and "is_block_trade" not in q


def test_orderbook_levels_and_best_bids(kalshi_api: KalshiMock) -> None:
    k = client(kalshi_api)
    book = k.orderbook("KXSAMPLE-26NOV05-A", depth=2)
    assert kalshi_api.requests[-1].url.path == f"{KALSHI_PREFIX}/markets/KXSAMPLE-26NOV05-A/orderbook"
    assert kalshi_api.requests[-1].url.params["depth"] == "2"
    raw = golden("kalshi/orderbook")["orderbook_fp"]
    assert [(lv.price_dollars, lv.count_fp) for lv in book.yes] == [tuple(x) for x in raw["yes_dollars"]]
    assert [(lv.price_dollars, lv.count_fp) for lv in book.no] == [tuple(x) for x in raw["no_dollars"]]
    assert book.best_yes_bid == book.yes[-1] and book.best_no_bid == book.no[-1]
    assert book.ticker == "KXSAMPLE-26NOV05-A"
    empty = skewtape.KalshiOrderbook.from_raw("T", {"orderbook_fp": {"yes_dollars": [], "no_dollars": []}})
    assert empty.best_yes_bid is None and empty.best_no_bid is None
    k.orderbook("KXSAMPLE-26NOV05-A")
    assert "depth" not in kalshi_api.requests[-1].url.params


def test_candlesticks_series_period_and_window(kalshi_api: KalshiMock) -> None:
    k = client(kalshi_api)
    ticker = "KXSAMPLE-26NOV05-A"
    sticks = k.candlesticks(ticker, period="1m", since=dt.datetime(2026, 11, 11, 18, tzinfo=UTC), until=1794427200)
    req = kalshi_api.requests[-1]
    assert req.url.path == f"{KALSHI_PREFIX}/series/KXSAMPLE/markets/{ticker}/candlesticks"
    assert dict(req.url.params) == {"start_ts": "1794420000", "end_ts": "1794427200", "period_interval": "1"}
    want = golden("kalshi/candlesticks")["candlesticks"]
    assert [int(s.end_period.timestamp()) for s in sticks] == [s["end_period_ts"] for s in want]
    assert all(s.period_minutes == 1 for s in sticks)
    assert sticks[0].start_period == sticks[0].end_period - dt.timedelta(minutes=1)
    quiet = [s for s in sticks if s.price.open_dollars is None]
    traded = [s for s in sticks if s.price.open_dollars is not None]
    assert quiet and traded
    assert traded[0].price.close_dollars == traded[0].raw["price"]["close_dollars"]
    assert quiet[0].yes_bid.close_dollars == quiet[0].raw["yes_bid"]["close_dollars"]
    assert sticks[-1].yes_ask.open_dollars == want[-1]["yes_ask"]["open_dollars"]
    assert sticks[-1].volume_fp == want[-1]["volume_fp"] and sticks[-1].open_interest_fp == want[-1]["open_interest_fp"]
    # 1h maps to Kalshi's 60, 1440 passes as minutes, until defaults to now, and series_ticker overrides the derivation.
    k.candlesticks(ticker, period="1h", since=1794420000)
    q = kalshi_api.requests[-1].url.params
    assert q["period_interval"] == "60" and q["end_ts"] == str(int(NOW))
    with pytest.raises(skewtape.KalshiError):
        k.candlesticks(ticker, period=1440, since=1794420000, series_ticker="OTHER")
    assert kalshi_api.requests[-1].url.path.startswith(f"{KALSHI_PREFIX}/series/OTHER/")
    with pytest.raises(skewtape.ConfigurationError):
        k.candlesticks(ticker, period="5m", since=1794420000)
    assert skewtape.series_ticker_of("KXSAMPLETEMP-26NOV06-T50") == "KXSAMPLETEMP"


def test_join_helpers_use_the_shared_ticker(kalshi_api: KalshiMock) -> None:
    k = client(kalshi_api)
    event = golden("matched_event")
    kalshi_member = event["members"][0]
    assert kalshi_member["venue"] == "kalshi"
    page1 = golden("kalshi/markets_page1")["markets"]
    event["members"][0] = dict(kalshi_member, market_id=page1[0]["ticker"])
    event["members"].append(dict(kalshi_member, market_id=page1[1]["ticker"]))
    event["members"].append(dict(kalshi_member, venue="kalshi_dflow", market_id="RETIRED-VENUE-TICKER"))  # retired 20 Nov 2026: not a Kalshi ticker
    event["members"].append(dict(kalshi_member, venue="kalshi", market_id=page1[2]["ticker"], status="inactive"))
    assert k.tickers(event) == [page1[0]["ticker"], page1[1]["ticker"]]
    assert k.tickers(event, include_inactive=True) == [m["ticker"] for m in page1]
    markets = k.markets_for(event)
    assert [m.ticker for m in markets] == [page1[0]["ticker"], page1[1]["ticker"]]
    assert len(kalshi_api.requests) == 1
    q = kalshi_api.requests[0].url.params
    assert q["tickers"] == f"{page1[0]['ticker']},{page1[1]['ticker']}"
    # The generated MatchedEvent works the same, and an event with no Kalshi member asks nothing.
    typed = skewtape.Skewtape(api_key="st_test_key", httpx_client=httpx.Client(base_url=skewtape.DEFAULT_BASE_URL, transport=httpx.MockTransport(lambda r: httpx.Response(200, json=event)))).events.get("st_evt_00412")
    assert k.tickers(typed) == [page1[0]["ticker"], page1[1]["ticker"]]
    assert k.markets_for({"members": [{"venue": "polymarket", "market_id": "0x1", "status": "active"}]}) == []
    assert len(kalshi_api.requests) == 1


def test_no_request_reaches_a_skewtape_host_and_no_api_key_leaves(kalshi_api: KalshiMock) -> None:
    sk = skewtape.Skewtape(api_key="st_test_key_never_sent_to_kalshi", httpx_client=httpx.Client(base_url=skewtape.DEFAULT_BASE_URL, transport=kalshi_api.transport()))
    k = sk.kalshi(httpx_client=httpx.Client(transport=kalshi_api.transport()), clock=lambda: NOW)
    assert k.authenticated is False
    every_call(k)
    assert len(kalshi_api.requests) >= 7
    assert kalshi_api.hosts() == {"external-api.kalshi.com"}
    assert not any(r.url.host.endswith("skewtape.com") for r in kalshi_api.requests)
    for r in kalshi_api.requests:
        assert "X-API-Key" not in r.headers
        assert "st_test_key_never_sent_to_kalshi" not in str(dict(r.headers))
        assert r.headers["User-Agent"] == f"skewtape-python/{skewtape.__version__}"
        assert r.headers["Accept"] == "application/json"
        assert r.method == "GET"
    # A standalone client reaches the same host.
    assert skewtape.Kalshi(httpx_client=httpx.Client(transport=kalshi_api.transport())).base_url == skewtape.DEFAULT_KALSHI_BASE_URL


def test_nothing_is_written_to_disk(kalshi_api: KalshiMock, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every call runs with every way of writing a file refused, in an empty
    working directory that must stay empty."""

    def refuse(name: str):
        def guard(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError(f"the Kalshi client wrote to disk through {name}: {args[:2]}")

        return guard

    real_open = builtins.open

    def read_only_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if any(c in mode for c in "wax+"):
            raise AssertionError(f"the Kalshi client opened {file!r} for writing ({mode})")
        return real_open(file, mode, *args, **kwargs)

    real_os_open = os.open

    def read_only_os_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC):
            raise AssertionError(f"the Kalshi client opened {path!r} for writing (flags {flags})")
        return real_os_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    monkeypatch.setattr(builtins, "open", read_only_open)
    monkeypatch.setattr(io, "open", read_only_open)
    monkeypatch.setattr(os, "open", read_only_os_open)
    for mod, names in (
        (os, ["mkdir", "makedirs", "rename", "replace", "remove", "unlink", "write", "link", "symlink", "truncate"]),
        (shutil, ["copyfile", "copy", "copy2", "copytree", "move"]),
        (tempfile, ["mkstemp", "mkdtemp", "NamedTemporaryFile", "TemporaryFile", "SpooledTemporaryFile", "TemporaryDirectory"]),
        (pathlib.Path, ["write_text", "write_bytes", "mkdir", "touch", "rename", "replace", "unlink"]),
    ):
        for name in names:
            monkeypatch.setattr(mod, name, refuse(f"{mod.__name__ if hasattr(mod, '__name__') else 'Path'}.{name}"))
    monkeypatch.chdir(tmp_path)
    k = client(kalshi_api)
    every_call(k)
    kalshi_api.rate_limit_next = 1
    k.market("KXSAMPLE-26NOV05-A")
    with pytest.raises(skewtape.KalshiError):
        k.market("KXNOTHING-1")
    k.close()
    assert list(tmp_path.iterdir()) == []


def test_429_backs_off_then_raises(kalshi_api: KalshiMock) -> None:
    sleeps: list[float] = []
    k = client(kalshi_api, sleeps)
    kalshi_api.rate_limit_next = 2
    k.orderbook("KXSAMPLE-26NOV05-A")
    assert sleeps == [0.5, 1.0]
    assert len(kalshi_api.requests) == 3
    kalshi_api.rate_limit_next = 4
    sleeps.clear()
    with pytest.raises(skewtape.KalshiError) as exc:
        k.orderbook("KXSAMPLE-26NOV05-A")
    assert sleeps == [0.5, 1.0, 2.0]
    err = exc.value
    assert err.status == 429 and err.code == "too_many_requests" and err.message == "too many requests"
    assert err.retry_after is None and err.details is None
    assert isinstance(err, skewtape.SkewtapeError)
    # Retry-After is honoured when Kalshi sends one; max_retries=0 retries nothing.
    kalshi_api.rate_limit_next = 1
    kalshi_api.retry_after = "3"
    sleeps.clear()
    k.orderbook("KXSAMPLE-26NOV05-A")
    assert sleeps == [3.0]
    kalshi_api.rate_limit_next = 1
    with pytest.raises(skewtape.KalshiError):
        client(kalshi_api, max_retries=0).orderbook("X")
    with pytest.raises(skewtape.ConfigurationError):
        client(kalshi_api, max_retries=-1)


def test_a_redirect_is_not_followed() -> None:
    # httpx follows no redirect by default: a 3xx is a KalshiError naming
    # its status, as the TypeScript client says it too.
    seen: list[httpx.Request] = []

    def moved(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(302, headers={"Location": "https://blocked.example/"}, text="<html>moved</html>")

    k = skewtape.Kalshi(httpx_client=httpx.Client(transport=httpx.MockTransport(moved)), max_retries=0)
    with pytest.raises(skewtape.KalshiError) as err:
        k.orderbook("KXNOTHING-1")
    assert err.value.status == 302
    assert len(seen) == 1


def test_both_error_shapes(kalshi_api: KalshiMock) -> None:
    k = client(kalshi_api)
    with pytest.raises(skewtape.KalshiError) as exc:
        k.market("KXNOTHING-1")
    assert exc.value.status == 404 and exc.value.code == "not_found" and exc.value.message == "market not found"
    nested = kalshi_error(401, {}, b'{"error":{"code":"authentication_error","message":"We could not authenticate your request","details":"INCORRECT_API_KEY_SIGNATURE"}}')
    assert nested.code == "authentication_error" and nested.details == "INCORRECT_API_KEY_SIGNATURE" and nested.status == 401
    assert str(nested) == "We could not authenticate your request [authentication_error]"
    blank = kalshi_error(502, {"Retry-After": "1"}, b"<html>bad gateway</html>")
    assert blank.message == "Kalshi HTTP 502" and blank.code is None and blank.retry_after == 1.0
    with pytest.raises(skewtape.KalshiError):
        skewtape.Kalshi(httpx_client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b"not json")))).market("X")
    with pytest.raises(skewtape.KalshiError):
        skewtape.Kalshi(httpx_client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"markets": []})))).market("X")


def _verify_signed(request: httpx.Request, public_key: Any, access_key: str, path: str) -> None:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ed25519, padding

    assert request.headers["KALSHI-ACCESS-KEY"] == access_key
    ts = request.headers["KALSHI-ACCESS-TIMESTAMP"]
    assert ts == str(int(NOW * 1000))
    message = f"{ts}GET{path}".encode()
    signature = base64.b64decode(request.headers["KALSHI-ACCESS-SIGNATURE"])
    if isinstance(public_key, ed25519.Ed25519PublicKey):
        public_key.verify(signature, message)
    else:
        public_key.verify(signature, message, padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())


def test_signing_with_ed25519_and_rsa_keys(kalshi_api: KalshiMock) -> None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519, rsa

    ticker = "KXSAMPLE-26NOV05-A"
    for private in (ed25519.Ed25519PrivateKey.generate(), rsa.generate_private_key(public_exponent=65537, key_size=2048)):
        pem = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
        kalshi_api.requests.clear()
        k = client(kalshi_api, access_key="key-id-1", private_key=pem)
        assert k.authenticated is True
        k.orderbook(ticker, depth=5)
        req = kalshi_api.requests[-1]
        assert "depth=5" in str(req.url)
        # The signed path is the request path without the query string.
        _verify_signed(req, private.public_key(), "key-id-1", f"{KALSHI_PREFIX}/markets/{ticker}/orderbook")
        list(k.markets(status="open"))
        _verify_signed(kalshi_api.requests[-1], private.public_key(), "key-id-1", f"{KALSHI_PREFIX}/markets")
    # A public client signs nothing.
    kalshi_api.requests.clear()
    client(kalshi_api).orderbook(ticker)
    assert not any(h.startswith("kalshi-access") for h in kalshi_api.requests[-1].headers)


def test_key_configuration(kalshi_api: KalshiMock, monkeypatch: pytest.MonkeyPatch) -> None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    pem = ed25519.Ed25519PrivateKey.generate().private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    with pytest.raises(skewtape.ConfigurationError, match="together"):
        client(kalshi_api, access_key="key-id-1")
    with pytest.raises(skewtape.ConfigurationError, match="together"):
        client(kalshi_api, private_key=pem)
    with pytest.raises(skewtape.ConfigurationError, match="not a PEM private key"):
        client(kalshi_api, access_key="key-id-1", private_key="-----BEGIN PRIVATE KEY-----\nnope\n-----END PRIVATE KEY-----\n")
    # The key comes from the arguments only: tape's own variable names, set in
    # the environment, change nothing (the client stays public, nothing is signed).
    monkeypatch.setenv("KALSHI_ACCESS_KEY", "key-from-env")
    monkeypatch.setenv("KALSHI_PRIVATE_KEY_PEM", pem)
    k = client(kalshi_api)
    assert k.authenticated is False
    k.orderbook("X")
    assert not any(h.lower().startswith("kalshi-access") for h in kalshi_api.requests[-1].headers)
    # Without the cryptography package a key is refused with the install hint; public calls still work.
    monkeypatch.setitem(sys.modules, "cryptography", None)
    monkeypatch.setitem(sys.modules, "cryptography.exceptions", None)
    with pytest.raises(skewtape.ConfigurationError, match=r"skewtape\[kalshi\]"):
        client(kalshi_api, access_key="key-id-1", private_key=pem)
    monkeypatch.delenv("KALSHI_ACCESS_KEY")
    monkeypatch.delenv("KALSHI_PRIVATE_KEY_PEM")
    client(kalshi_api).orderbook("X")


def test_the_skewtape_client_hands_out_an_independent_kalshi_client(kalshi_api: KalshiMock) -> None:
    with skewtape.Skewtape(api_key="st_test_key", httpx_client=httpx.Client(transport=kalshi_api.transport())) as sk:
        with sk.kalshi(httpx_client=httpx.Client(transport=kalshi_api.transport()), base_url="https://api.elections.kalshi.com/trade-api/v2/") as k:
            assert isinstance(k, skewtape.Kalshi)
            assert k.base_url == "https://api.elections.kalshi.com/trade-api/v2"
            k.orderbook("X")
    assert kalshi_api.requests[-1].url.host == "api.elections.kalshi.com"
    assert kalshi_api.requests[-1].url.path == f"{KALSHI_PREFIX}/markets/X/orderbook"


def test_an_orderbook_in_an_unknown_shape_is_refused(kalshi_api: KalshiMock) -> None:
    with pytest.raises(skewtape.KalshiError, match="orderbook_fp"):
        skewtape.KalshiOrderbook.from_raw("T", {"orderbook": {"yes": [[42, 10]], "no": []}})
    with pytest.raises(skewtape.KalshiError):
        skewtape.KalshiOrderbook.from_raw("T", {"orderbook_fp": None})
    k = skewtape.Kalshi(httpx_client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"book": {}}))), clock=lambda: NOW)
    with pytest.raises(skewtape.KalshiError):
        k.orderbook("T")
    empty = skewtape.KalshiOrderbook.from_raw("T", {"orderbook_fp": {"yes_dollars": None, "no_dollars": []}})
    assert empty.yes == [] and empty.no == [] and empty.best_yes_bid is None


def test_a_candlestick_with_no_end_has_no_period() -> None:
    stick = skewtape.KalshiCandlestick.from_raw({"price": {}, "yes_bid": {}, "yes_ask": {}, "volume_fp": "0.00", "open_interest_fp": "1.00"}, 60)
    assert stick.end_period is None and stick.start_period is None
