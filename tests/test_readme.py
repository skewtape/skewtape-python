"""The README's quickstart runs as written against the mock API (the first
python block of the README, exec'd with the key in the environment and
httpx.Client pointed at the mock), so a field that does not exist or a call
that does not fail make sdk-test, and the key format is the real one."""

from __future__ import annotations

import re
from pathlib import Path

import httpx
import pytest

from conftest import MockAPI, golden

README = Path(__file__).resolve().parents[1] / "README.md"


def test_readme_quickstart_runs_against_the_mock(api: MockAPI, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    text = README.read_text()
    assert "st_live_" in text and "sk_live_" not in text, "Skewtape keys are st_live_; sk_live_ is Stripe's prefix"
    blocks = re.findall(r"```python\n(.*?)\n```", text, re.S)
    assert blocks, "the README has a python block"
    quickstart = blocks[0]
    monkeypatch.setenv("SKEWTAPE_API_KEY", "st_test_key")
    # Markets on two pages: the quickstart reads the first only (launch-gaps
    # review, #6), one call against a Free plan's monthly calls.
    markets = golden("markets")["data"]
    api.pages["/v1/markets"] = [{"data": markets, "next_cursor": "page2"}, {"_cursor": "page2", "data": markets, "next_cursor": None}]
    real_client = httpx.Client

    class MockClient(real_client):  # type: ignore[misc,valid-type]
        def __init__(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
            kwargs.setdefault("transport", api.transport())
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", MockClient)
    exec(compile(quickstart, str(README), "exec"), {"__name__": "readme_quickstart"})  # noqa: S102
    out = capsys.readouterr().out
    paths = [r.url.path for r in api.requests]
    for path in ("/v1/venues", "/v1/matched_events", "/v1/matched_events/st_evt_00412", "/v1/markets", "/v1/fills"):
        assert path in paths, f"the quickstart calls {path}"
    assert len([r for r in api.requests if r.url.path == "/v1/markets"]) == 1, "one page of markets, not every page"
    fills = [r for r in api.requests if r.url.path == "/v1/fills"][0]
    assert fills.url.params["from"].startswith("2026-11-02T00:00:00"), "the fills window is the docs' dated one"
    assert fills.url.params["to"].startswith("2026-11-03T00:00:00")
    assert all(r.headers["X-API-Key"] == "st_test_key" for r in api.requests)
    assert golden("matched_event")["event_id"] in out
    assert str(golden("fills")["data"][0]["price"]) in out, "the fill line prints a field that exists"


def test_readme_kalshi_block_runs_against_the_mocks(api: MockAPI, kalshi_api, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """The Kalshi section's block, run after the quickstart (it uses its sk and
    since), each host routed to its mock: Skewtape's API to the API mock,
    Kalshi's to the Kalshi mock."""
    blocks = re.findall(r"```python\n(.*?)\n```", README.read_text(), re.S)
    kalshi_blocks = [b for b in blocks if "sk.kalshi(" in b]
    assert len(kalshi_blocks) == 1, "the README has one Kalshi block"
    monkeypatch.setenv("SKEWTAPE_API_KEY", "st_test_key")

    def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "external-api.kalshi.com":
            return kalshi_api.handler(request)
        return api.handler(request)

    real_client = httpx.Client

    class MockClient(real_client):  # type: ignore[misc,valid-type]
        def __init__(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
            kwargs.setdefault("transport", httpx.MockTransport(route))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", MockClient)
    scope: dict = {"__name__": "readme_kalshi"}
    exec(compile(blocks[0], str(README), "exec"), scope)  # noqa: S102
    exec(compile(kalshi_blocks[0], str(README), "exec"), scope)  # noqa: S102
    kalshi_paths = [r.url.path for r in kalshi_api.requests]
    member = golden("matched_event")["members"][0]["market_id"]
    assert kalshi_api.hosts() == {"external-api.kalshi.com"}
    assert "/trade-api/v2/markets" in kalshi_paths, "markets_for: one /markets?tickers= request"
    assert f"/trade-api/v2/markets/{member}/orderbook" in kalshi_paths
    assert "/trade-api/v2/markets/trades" in kalshi_paths
    assert f"/trade-api/v2/series/{member.split('-', 1)[0]}/markets/{member}/candlesticks" in kalshi_paths
    assert scope["sticks"], "the candlesticks call returns sticks"
    assert not any("X-API-Key" in r.headers for r in kalshi_api.requests)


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


def test_readme_backtest_runs_against_the_mock(api: MockAPI, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    blocks = re.findall(r"```python\n(.*?)\n```", README.read_text(), re.S)
    backtest = [b for b in blocks if "sk.backtest(" in b]
    assert len(backtest) == 1, "the README has one backtest block"
    monkeypatch.setenv("SKEWTAPE_API_KEY", "st_test_key")
    api.pages["/v1/fees"] = [{"_cursor": None, "data": [KALSHI_ROW], "next_cursor": None}]
    real_client = httpx.Client

    class MockClient(real_client):  # type: ignore[misc,valid-type]
        def __init__(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
            kwargs.setdefault("transport", api.transport())
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", MockClient)
    scope = {"__name__": "readme_backtest"}
    exec(compile("import skewtape\nfrom datetime import datetime, timezone\nsk = skewtape.Skewtape()\n" + backtest[0], str(README), "exec"), scope)  # noqa: S102
    out = capsys.readouterr().out.split("\n")
    # At 6 decimals: fees 1.68 and 0.49476; 70 shares worth 1 each after the yes resolution.
    assert out[0] == "46.425240 48.600000 2.174760"
    assert out[1] == "yes resolved yes 46425240"
    assert not [r for r in api.requests if r.url.path in ("/v1/fills", "/v1/candles")], "priced trades on a resolved market read no history: the example runs on Free and History"


def test_readme_routing_block_runs() -> None:
    """The routing section's block runs as written, its names for the
    developer's own values (an address, a code, signers, CLOB and DFlow
    accounts, a Hyperliquid builder) bound to stand-ins: it builds the
    orders, the request and the approval, signs nothing and sends nothing."""
    blocks = [b for b in re.findall(r"```python\n(.*?)\n```", README.read_text(), re.S) if "skewtape.route(" in b]
    assert len(blocks) == 1, "the README has one routing block"
    scope: dict = {
        "__name__": "readme_route",
        "your_address": "0x" + "11" * 20,
        "your_builder_code": "0x" + "22" * 32,
        "your_signer": lambda typed_data: "0x" + "33" * 64 + "1b",
        "your_clob_api_key_id": "api-key-id",
        "usdc_mint": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
        "outcome_mint": "4vJ9JU1bJJE96FWSJKvHsmmFADCg4gpZQff4P3bkLKi",
        "your_users_wallet": "8qbHbw2BbbTHBW1sbeqakYXVKRQM8Ne7pLK7m6CVfeR",
        "your_fee_token_account": "CktRuQ2mttgRGkXJtyksdKHjUdc2C4TgDzyB98oEzy8",
        "your_builder_address": "0x" + "44" * 20,
        "your_api_wallet_signer": lambda typed_data: "0x" + "55" * 64 + "1c",
    }

    def no_network(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError("the routing block made a request")

    real_send = httpx.Client.send
    httpx.Client.send = no_network  # type: ignore[method-assign]
    try:
        exec(compile(blocks[0], str(README), "exec"), scope)  # noqa: S102
    finally:
        httpx.Client.send = real_send  # type: ignore[method-assign]
    assert scope["order"].typed_data["message"]["builder"] == "0x" + "22" * 32
    assert scope["request"].params["platformFeeScale"] == "50"
    assert scope["hl"].action["builder"] == {"b": "0x" + "44" * 20, "f": 10}
    assert scope["body"]["action"] == scope["hl"].action and scope["body"]["signature"]["v"] == 28
    assert scope["approval"].action["builder"] == "0x" + "44" * 20
