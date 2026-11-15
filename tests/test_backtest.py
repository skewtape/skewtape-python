"""sk.backtest and run_backtest: every vector of conformance/backtest.json
(the TypeScript SDK runs the same file), then the client wrapper end to end
against the mock API."""

from __future__ import annotations

import datetime as dt

import httpx
import pytest

import skewtape
from conftest import MockAPI, conformance, golden
from skewtape.backtest import fraction_str, round_half_up
from fractions import Fraction

UTC = dt.timezone.utc


def _run(inputs: dict) -> skewtape.BacktestResult:
    return skewtape.run_backtest(
        inputs["trades"],
        as_of=inputs["as_of"],
        fees=inputs["fees"],
        markets=inputs.get("markets", []),
        resolutions=inputs.get("resolutions", []),
        fills=inputs.get("fills", []),
        candles=inputs.get("candles", []),
        **inputs.get("options", {}),
    )


@pytest.mark.parametrize("vector", conformance("backtest")["vectors"], ids=lambda v: v["name"])
def test_conformance_vector(vector: dict) -> None:
    if "want_error" in vector:
        with pytest.raises(skewtape.BacktestError) as info:
            _run(vector["inputs"])
        assert info.value.code == vector["want_error"]
        return
    got = _run(vector["inputs"]).to_dict()
    for w in got["warnings"]:
        assert w.pop("message"), "every warning has a sentence"
    assert got == vector["want"]


def test_the_vectors_cover_what_the_task_asks() -> None:
    names = {v["name"] for v in conformance("backtest")["vectors"]}
    assert {"golden_kalshi_resolved_yes", "polymarket_real_fills_replay", "history_prices_prefer_fills", "maker_fees", "void_payout"} <= names
    replay = next(v for v in conformance("backtest")["vectors"] if v["name"] == "polymarket_real_fills_replay")
    assert [t["fee_raw"] for t in replay["want"]["trades"]] == replay["real_fill_fees"], "replayed fees equal the fees recorded on chain"


def test_the_golden_in_dollars() -> None:
    golden_vector = next(v for v in conformance("backtest")["vectors"] if v["name"] == "golden_kalshi_resolved_yes")
    totals = _run(golden_vector["inputs"]).totals
    assert str(totals.pnl) == "18.05899000"
    assert str(totals.pnl_before_fees) == "21.10000000"
    assert str(totals.fees) == "3.04101000"


def test_exact_numbers() -> None:
    assert fraction_str(Fraction(58, 100)) == "0.58"
    assert fraction_str(Fraction(-3)) == "-3"
    assert fraction_str(Fraction(1, 3)) == "1/3"
    assert fraction_str(Fraction(3500000, 5072464)) == "218750/317029"
    assert fraction_str(Fraction(1, 8)) == "0.125"
    assert fraction_str(Fraction(-1, 40)) == "-0.025"
    assert round_half_up(Fraction(5, 2)) == 3 and round_half_up(Fraction(-5, 2)) == -2 and round_half_up(Fraction(7, 3)) == 2
    # A float price is read as its shortest decimal, as JavaScript reads it.
    result = skewtape.run_backtest(
        [{"venue": "kalshi", "market_id": "M", "token_id": "yes", "side": "buy", "ts": "2026-11-02T00:00:00Z", "size": 3, "price": 0.1, "decimals": 8}],
        as_of="2026-11-03T00:00:00Z",
        fees=[{"venue": "kalshi", "category": "*", "effective_from": "2026-01-01T00:00:00Z", "formula": "zero", "rounding": "none", "taker_params": {}, "maker_rebate_params": {}}],
    )
    assert result.trades[0].notional_raw == 30_000_000 and result.trades[0].to_dict()["price"] == "0.1"


def test_options_are_checked() -> None:
    v = next(v for v in conformance("backtest")["vectors"] if v["name"] == "golden_kalshi_resolved_yes")["inputs"]
    for options in ({"prefer": "candles_only"}, {"on_missing_fee": "guess"}, {"void_payout": "1.5"}):
        with pytest.raises(skewtape.BacktestError):
            _run(dict(v, options=options))
    with pytest.raises(skewtape.BacktestError, match="unknown fields"):
        _run(dict(v, trades=[dict(v["trades"][0], leverage=3)]))
    with pytest.raises(skewtape.BacktestError, match="needs"):
        _run(dict(v, trades=[{k: x for k, x in v["trades"][0].items() if k != "token_id"}]))


# ---- sk.backtest against the mock API ------------------------------------------

KX = "KXKBORFI-26NOV030430SAMKTW-Y"
KALSHI_ROW = {
    "category": "quadratic:1",
    "effective_from": "2026-07-07T00:00:00Z",
    "effective_to": None,
    "formula": "quadratic",
    "maker_rebate_params": {},
    "min_fee_micros": None,
    "rounding": "up",
    "schema_version": "1.0.0",
    "source_url": "https://kalshi.com/docs/kalshi-fee-schedule.pdf",
    "taker_params": {"rate_micros": 70000, "round_step_micros": 1},
    "venue": "kalshi",
}


def _kalshi_fill(ts: str, size_raw: int, notional_raw: int, trade_id: str) -> dict:
    base = golden("fills")["data"][0]
    return dict(base, venue="kalshi", market_id=KX, token_id="yes", ts=ts, size_raw=size_raw, notional_raw=notional_raw, decimals=8,
                price=notional_raw / size_raw, tx_hash=trade_id, log_index=0, block_number=None, fee_raw=None, contract_version="v1")


def _serve(api: MockAPI) -> None:
    kalshi_market = golden("markets")["data"][0]
    assert kalshi_market["market_id"] == KX and kalshi_market["fee_category"] == "quadratic:1"
    api.pages["/v1/fees"] = [{"_cursor": None, "data": [KALSHI_ROW], "next_cursor": None}]
    api.pages["/v1/markets"] = [{"_cursor": None, "data": [kalshi_market], "next_cursor": None}]
    other = dict(golden("resolutions")["data"][0], market_id="KXOTHER-1")
    api.pages["/v1/resolutions"] = [{"_cursor": None, "data": [golden("resolutions")["data"][0], other], "next_cursor": None}]
    api.pages["/v1/fills"] = [{"_cursor": None, "data": [_kalshi_fill("2026-11-02T09:30:00Z", 2_000_000_000, 900_000_000, "t1"), _kalshi_fill("2026-11-02T14:30:00Z", 1_000_000_000, 480_000_000, "t2")], "next_cursor": None}]


def test_sk_backtest_reads_what_it_needs(sk: skewtape.Skewtape, api: MockAPI) -> None:
    _serve(api)
    result = sk.backtest(
        [
            {"venue": "kalshi", "market_id": KX, "token_id": "yes", "side": "buy", "ts": "2026-11-02T10:00:00Z", "size": "10"},
            skewtape.Trade(venue="kalshi", market_id=KX, token_id="yes", side="sell", ts=dt.datetime(2026, 11, 2, 15, tzinfo=UTC), size="4", price="0.5"),
        ],
        as_of=dt.datetime(2026, 11, 4, tzinfo=UTC),
    )
    paths = [r.url.path for r in api.requests]
    assert paths.count("/v1/fees") == 1 and api.requests[paths.index("/v1/fees")].url.params["venue"] == "kalshi"
    markets_req = api.requests[paths.index("/v1/markets")]
    assert markets_req.url.params.get_list("market_id") == [KX] and markets_req.url.params["venue"] == "kalshi"
    res_req = api.requests[paths.index("/v1/resolutions")]
    assert res_req.url.params.get_list("market_id") == [KX] and res_req.url.params["limit"] == "1000", "its markets' resolutions only"
    assert "created_since" not in res_req.url.params
    fill_reqs = [r for r in api.requests if r.url.path == "/v1/fills"]
    windows = [(r.url.params["from"][:19], r.url.params["to"][:26]) for r in fill_reqs]
    assert windows == [("2026-11-01T10:00:00", "2026-11-02T10:00:00.000001")], "a day up to the priceless trade, its own time in; resolved by as_of: no mark read"
    t0, t1 = result.trades
    assert t0.price_source == "fill" and t0.price == Fraction(45, 100) and t0.decimals == 8, "the last fill at or before 10:00, its decimals"
    assert t0.fee_raw == 17_325_000 and t0.fee_category == "quadratic:1"  # 0.07 x 10 x 0.45 x 0.55
    assert t1.price_source == "given" and t1.fee_raw == 7_000_000  # 0.07 x 4 x 0.5 x 0.5
    (pos,) = result.positions
    assert pos.status == "resolved" and pos.outcome == "yes" and pos.value_raw == 600_000_000
    assert result.totals.complete and result.totals.pnl_raw == 600_000_000 - 450_000_000 - 17_325_000 + 200_000_000 - 7_000_000


def test_sk_backtest_takes_what_it_is_given(sk: skewtape.Skewtape, api: MockAPI) -> None:
    golden_vector = next(v for v in conformance("backtest")["vectors"] if v["name"] == "golden_kalshi_resolved_yes")["inputs"]
    result = sk.backtest(
        golden_vector["trades"],
        as_of=dt.datetime(2026, 11, 4, tzinfo=UTC),
        fees=golden_vector["fees"],
        markets=golden_vector["markets"],
        resolutions=golden_vector["resolutions"],
        history="none",
    )
    assert api.requests == [], "everything passed in: no request"
    assert result.totals.pnl_raw == 1_805_899_000


def test_sk_backtest_candles_history(sk: skewtape.Skewtape, api: MockAPI) -> None:
    _serve(api)
    candle = dict(golden("candles")["data"][0], venue="kalshi", market_id=KX, token_id="yes", ts="2026-11-02T08:00:00Z", close=0.4, decimals=8)
    api.pages["/v1/candles"] = [{"_cursor": None, "data": [candle], "next_cursor": None}]
    result = sk.backtest([{"venue": "kalshi", "market_id": KX, "token_id": "yes", "side": "buy", "ts": "2026-11-02T10:00:00Z", "size": "1"}], as_of=dt.datetime(2026, 11, 4, tzinfo=UTC), history="candles", candle_res="1h")
    candle_reqs = [r for r in api.requests if r.url.path == "/v1/candles"]
    assert candle_reqs and all(r.url.params["res"] == "1h" for r in candle_reqs)
    assert not [r for r in api.requests if r.url.path == "/v1/fills"]
    assert result.trades[0].price_source == "candle" and result.trades[0].price == Fraction(2, 5)


def test_sk_backtest_refuses_bad_options(sk: skewtape.Skewtape) -> None:
    with pytest.raises(skewtape.ConfigurationError):
        sk.backtest([], history="orderbook")
    with pytest.raises(skewtape.ConfigurationError):
        sk.backtest([], candle_res="5m")


def test_sk_backtest_price_missing_names_the_trade(sk: skewtape.Skewtape, api: MockAPI) -> None:
    _serve(api)
    api.pages["/v1/fills"] = [{"_cursor": None, "data": [], "next_cursor": None}]
    with pytest.raises(skewtape.BacktestError) as info:
        sk.backtest([{"venue": "kalshi", "market_id": KX, "token_id": "yes", "side": "buy", "ts": "2026-11-02T10:00:00Z", "size": "1"}], as_of=dt.datetime(2026, 11, 4, tzinfo=UTC))
    assert info.value.code == "price_missing" and "trade 0" in str(info.value)


def _windowed(api: MockAPI) -> None:
    """The fees and the market as _serve has them; resolutions, fills and
    candles filtered as the API filters them."""
    _serve(api)
    for path in ("/v1/resolutions", "/v1/fills", "/v1/candles"):
        api.pages.pop(path, None)
    api.rows["/v1/resolutions"] = [dict(golden("resolutions")["data"][0], ts=golden("resolutions")["data"][0]["created_at"])]


def test_sk_backtest_reads_a_fill_at_the_trades_own_time(sk: skewtape.Skewtape, api: MockAPI) -> None:
    _windowed(api)
    fills = [_kalshi_fill("2026-11-02T09:30:00Z", 2_000_000_000, 900_000_000, "t1"), _kalshi_fill("2026-11-02T10:00:00Z", 1_000_000_000, 480_000_000, "t2")]
    api.rows["/v1/fills"] = fills
    trades = [{"venue": "kalshi", "market_id": KX, "token_id": "yes", "side": "buy", "ts": "2026-11-02T10:00:00Z", "size": "10"}]
    as_of = dt.datetime(2026, 11, 2, 20, tzinfo=UTC)  # before the market resolved: the position is marked
    got = sk.backtest(trades, as_of=as_of)
    want = skewtape.run_backtest(trades, as_of=as_of, fees=[KALSHI_ROW], markets=[golden("markets")["data"][0]], resolutions=api.rows["/v1/resolutions"], fills=fills)
    assert got.trades[0].price == Fraction(48, 100) == want.trades[0].price, "the fill at 10:00 itself"
    assert got.to_dict() == want.to_dict()
    assert got.positions[0].status == "open" and got.positions[0].mark_price == Fraction(48, 100)


def test_sk_backtest_daily_candles_with_the_default_lookback(sk: skewtape.Skewtape, api: MockAPI) -> None:
    _windowed(api)
    base = golden("candles")["data"][0]
    api.rows["/v1/candles"] = [
        dict(base, venue="kalshi", market_id=KX, token_id="yes", res="1d", ts="2026-11-01T00:00:00Z", close=0.4, decimals=8),
        dict(base, venue="kalshi", market_id=KX, token_id="yes", res="1d", ts="2026-11-02T00:00:00Z", close=0.5, decimals=8),
    ]
    result = sk.backtest(
        [{"venue": "kalshi", "market_id": KX, "token_id": "yes", "side": "buy", "ts": "2026-11-02T10:00:00Z", "size": "1"}],
        as_of=dt.datetime(2026, 11, 2, 20, tzinfo=UTC), history="candles", candle_res="1d",
    )
    (t,) = result.trades
    assert t.price_source == "candle" and t.price == Fraction(2, 5), "the day that ended at midnight, read a day early"
    (pos,) = result.positions
    assert pos.status == "open" and pos.mark_price == Fraction(2, 5), "the 2 Nov candle has not ended at as_of"
    starts = sorted(r.url.params["from"][:19] for r in api.requests if r.url.path == "/v1/candles")
    assert starts == ["2026-10-31T10:00:00"], "lookback plus one candle, the two windows merged"


def test_sk_backtest_settled_by_resolutions_reads_no_history(sk: skewtape.Skewtape, api: MockAPI) -> None:
    _windowed(api)
    result = sk.backtest(
        [{"venue": "kalshi", "market_id": KX, "token_id": "yes", "side": "buy", "ts": "2026-11-02T10:00:00Z", "size": "10", "price": "0.45"}],
        as_of=dt.datetime(2026, 11, 4, tzinfo=UTC),
    )
    assert not [r for r in api.requests if r.url.path in ("/v1/fills", "/v1/candles")], "priced trades, a resolved market: Free and History can run it"
    assert result.positions[0].status == "resolved" and result.totals.complete


def test_sk_backtest_reads_resolutions_a_hundred_markets_at_a_time(sk: skewtape.Skewtape, api: MockAPI) -> None:
    _windowed(api)
    ids = [f"KXM-{i:03d}" for i in range(101)]
    trades = [{"venue": "kalshi", "market_id": m, "token_id": "yes", "side": "buy", "ts": "2026-11-02T10:00:00Z", "size": "1", "price": "0.5"} for m in ids]
    sk.backtest(trades, as_of=dt.datetime(2026, 11, 4, tzinfo=UTC), history="none", on_missing_fee="zero")
    res_reqs = [r for r in api.requests if r.url.path == "/v1/resolutions"]
    assert [len(r.url.params.get_list("market_id")) for r in res_reqs] == [100, 1]
    assert res_reqs[1].url.params.get_list("market_id") == ["KXM-100"]


def test_a_withheld_fee_category_is_named() -> None:
    """Under a policy that masks a market's fee_category, the refusal says so;
    the trade's own fee_category is the way out."""
    market = {"venue": "polymarket", "market_id": "0xm", "blocked": True, "block_reason_code": "geo_policy", "fee_category": None,
              "outcomes": [{"label": "Yes", "token_id": "y"}, {"label": "No", "token_id": "n"}]}
    row = dict(KALSHI_ROW, venue="polymarket", category="crypto")
    trade = {"venue": "polymarket", "market_id": "0xm", "token_id": "y", "side": "buy", "ts": "2026-11-02T10:00:00Z", "size": "1", "price": "0.5"}
    with pytest.raises(skewtape.BacktestError) as info:
        skewtape.run_backtest([trade], as_of="2026-11-04T00:00:00Z", fees=[row], markets=[market])
    assert info.value.code == "fee_row_missing" and "withholds the fee_category of the markets of trades [0]" in str(info.value)
    result = skewtape.run_backtest([dict(trade, fee_category="crypto")], as_of="2026-11-04T00:00:00Z", fees=[row], markets=[market])
    assert result.trades[0].fee_category == "crypto"


def test_sk_backtest_reads_given_resolutions_once(sk: skewtape.Skewtape, api: MockAPI) -> None:
    """resolutions= is read once, whatever iterable it is: a generator over
    two markets settles both (it was drained by the first market's check,
    #44 round 2 B3), and nothing is fetched again. as_of may be a string."""
    _windowed(api)
    first = golden("resolutions")["data"][0]
    rows = [first, dict(first, market_id="KXM-2", seq=1)]
    trades = [
        {"venue": "kalshi", "market_id": m, "token_id": "yes", "side": "buy", "ts": "2026-11-02T10:00:00Z", "size": "10", "price": "0.45", "fee_category": "quadratic:1"}
        for m in (KX, "KXM-2")
    ]
    result = sk.backtest(trades, as_of="2026-11-04T00:00:00Z", resolutions=(r for r in rows))
    assert [p.status for p in result.positions] == ["resolved", "resolved"], "both settled by the one pass over the generator"
    assert not [r for r in api.requests if r.url.path in ("/v1/fills", "/v1/candles", "/v1/resolutions")]
    want = skewtape.run_backtest(trades, as_of="2026-11-04T00:00:00Z", fees=[KALSHI_ROW], markets=[golden("markets")["data"][0]], resolutions=rows)
    assert result.to_dict() == want.to_dict()
    with pytest.raises(skewtape.ConfigurationError):
        sk.backtest(trades, as_of=20261104)
