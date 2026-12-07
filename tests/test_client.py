from __future__ import annotations

import datetime as dt

import httpx
import pytest

import skewtape
from conftest import MockAPI, golden


def test_key_from_argument_or_environment(monkeypatch: pytest.MonkeyPatch, api: MockAPI) -> None:
    monkeypatch.delenv("SKEWTAPE_API_KEY", raising=False)
    with pytest.raises(skewtape.ConfigurationError):
        skewtape.Skewtape()
    monkeypatch.setenv("SKEWTAPE_API_KEY", "st_env")
    sk = skewtape.Skewtape(httpx_client=httpx.Client(base_url=skewtape.DEFAULT_BASE_URL, transport=api.transport()))
    sk.venues()
    sent = api.requests[-1].headers
    assert sent["X-API-Key"] == "st_env"
    assert sent["User-Agent"] == f"skewtape-python/{skewtape.__version__}"
    assert str(api.requests[-1].url) == "https://api.skewtape.com/v1/venues"


def test_markets_page_items_and_get(sk: skewtape.Skewtape, api: MockAPI) -> None:
    markets = list(sk.markets(venue="kalshi"))
    assert [m.market_id for m in markets] == [m["market_id"] for m in golden("markets")["data"]]
    assert api.requests[-1].url.params["venue"] == "kalshi"
    assert "limit" in api.requests[-1].url.params
    first = sk.markets.get("kalshi", markets[0].market_id)
    assert first.market_id == markets[0].market_id
    assert first.fee_category == "quadratic:1"
    # The Polymarket row is served whole: not blocked, no reason, its text set.
    poly = [m for m in markets if m.venue == "polymarket"][0]
    want = [m for m in golden("markets")["data"] if m["venue"] == "polymarket"][0]
    assert poly.blocked is False
    assert poly.block_reason_code is None
    assert poly.question == want["question"]


def test_events_paginate_and_get(sk: skewtape.Skewtape, api: MockAPI) -> None:
    event = golden("matched_event")
    second = dict(event, event_id="st_evt_00002", confidence=0.91)
    api.pages["/v1/matched_events"] = [
        {"_cursor": None, "data": [event], "next_cursor": "c2"},
        {"_cursor": "c2", "data": [second], "next_cursor": None},
    ]
    events = sk.events(min_confidence=0.9, resolution_equal=True, matched_after_resolution=False)
    assert [e.event_id for e in events] == [event["event_id"], "st_evt_00002"]
    first_req, second_req = [r for r in api.requests if r.url.path == "/v1/matched_events"]
    assert first_req.url.params["min_confidence"] == "0.9"
    assert first_req.url.params["resolution_equal"] == "true"
    assert first_req.url.params["matched_after_resolution"] == "false"
    assert "cursor" not in first_req.url.params
    assert second_req.url.params["cursor"] == "c2"
    pages = list(sk.events(min_confidence=0.9).pages())
    assert [p.next_cursor for p in pages] == ["c2", None]
    assert len(pages[0].items) == 1
    got = sk.events.get(event["event_id"])
    assert got.question_canonical == event["question_canonical"]
    assert got.members[0].venue == "kalshi"
    assert sk.events(min_confidence=0.9).first().event_id == event["event_id"]


def test_pairs_are_events_with_two_active_members(sk: skewtape.Skewtape, api: MockAPI) -> None:
    event = golden("matched_event")
    three = dict(event, event_id="st_evt_three", members=event["members"] + [dict(event["members"][0], venue="limitless")])
    inactive = dict(event, event_id="st_evt_inactive", members=[event["members"][0], dict(event["members"][1], status="inactive")])
    api.pages["/v1/matched_events"] = [{"_cursor": None, "data": [event, three, inactive], "next_cursor": None}]
    assert [e.event_id for e in sk.pairs()] == [event["event_id"]]
    assert sk.pairs.get(event["event_id"]).event_id == event["event_id"]
    api.pages["/v1/matched_events/st_evt_three"] = [{"_cursor": None, **three}]
    with pytest.raises(skewtape.NotFoundError):
        sk.pairs.get("st_evt_three")


def test_fills_since_until_and_leg(sk: skewtape.Skewtape, api: MockAPI) -> None:
    since = dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc)
    until = dt.datetime(2026, 11, 2, tzinfo=dt.timezone.utc)
    fills = list(sk.fills(event_id="st_evt_00412", since=since, until=until))
    assert len(fills) == len(golden("fills")["data"])
    params = api.requests[-1].url.params
    assert params["event_id"] == "st_evt_00412"
    assert params["from"].startswith("2026-11-01T00:00:00")
    assert params["to"].startswith("2026-11-02T00:00:00")
    assert params["leg"] == "maker"
    list(sk.fills(venue="kalshi", market_id="KXKBORFI-26NOV030430SAMKTW-Y", since=since, leg="all"))
    params = api.requests[-1].url.params
    assert params["leg"] == "all"
    assert "to" in params, "until defaults to now"


def test_candles_resolutions_fees_venues(sk: skewtape.Skewtape, api: MockAPI) -> None:
    since = dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc)
    candles = list(sk.candles(venue="kalshi", market_id="KXKBORFI-26NOV030430SAMKTW-Y", res="1h", since=since))
    assert len(candles) == len(golden("candles")["data"])
    assert api.requests[-1].url.params["res"] == "1h"
    assert len(list(sk.resolutions(venue="kalshi"))) == len(golden("resolutions")["data"])
    fees = list(sk.fees(venue="kalshi"))
    assert fees[0].venue == golden("fees")["data"][0]["venue"]
    venues = sk.venues()
    assert [v.key for v in venues] == [v["key"] for v in golden("venues")["data"]]


def test_retry_on_429_with_retry_after(sk: skewtape.Skewtape, api: MockAPI, sleeps: list[float]) -> None:
    api.rate_limit_next = 2
    api.retry_after = "3"
    venues = sk.venues()
    assert len(venues) == len(golden("venues")["data"])
    assert sleeps == [3.0, 3.0]
    assert len([r for r in api.requests if r.url.path == "/v1/venues"]) == 3


def test_429_past_the_retries_raises(sk: skewtape.Skewtape, api: MockAPI, sleeps: list[float]) -> None:
    api.rate_limit_next = 10
    with pytest.raises(skewtape.RateLimitError) as info:
        sk.venues()
    assert info.value.status == 429
    assert info.value.code == "rate_limited"
    assert info.value.retry_after == 2.0
    assert len(sleeps) == 3, "max_retries defaults to 3"


def test_errors_carry_the_envelope(sk: skewtape.Skewtape, api: MockAPI) -> None:
    api.errors["/v1/fills"] = (403, golden("error_forbidden_plan"))
    with pytest.raises(skewtape.ForbiddenPlanError) as info:
        list(sk.fills(venue="kalshi", since=dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc)))
    err = info.value
    assert err.status == 403
    assert err.code == "forbidden_plan"
    assert err.plan == golden("error_forbidden_plan")["error"]["plan"]
    assert err.docs_url.endswith("#forbidden_plan")
    assert err.message in str(err) and "forbidden_plan" in str(err)
    api.errors["/v1/venues"] = (401, {"error": {"code": "unauthorized", "message": "No valid API key.", "docs_url": "https://docs.skewtape.com/errors#unauthorized", "request_id": "req_1"}})
    with pytest.raises(skewtape.AuthenticationError):
        sk.venues()
    api.errors["/v1/markets"] = (403, {"error": {"code": "blocked", "message": "Withheld.", "docs_url": "", "request_id": "req_2", "block_reason_code": "geo_policy"}})
    with pytest.raises(skewtape.BlockedError) as blocked:
        list(sk.markets(venue="limitless"))
    assert blocked.value.block_reason_code == "geo_policy"
    with pytest.raises(skewtape.NotFoundError):
        sk.events.get("st_evt_missing")
    api.errors["/v1/fees"] = (500, {})
    with pytest.raises(skewtape.ServerError) as server:
        list(sk.fees())
    assert server.value.request_id == "req_err", "the header's request id when the body has none"


def test_quota_exceeded_is_raised_at_once(sk: skewtape.Skewtape, api: MockAPI, sleeps: list[float]) -> None:
    envelope = {
        "error": {
            "code": "quota_exceeded",
            "message": "Monthly call quota reached. It resets at resets_at, or upgrade for a higher limit.",
            "docs_url": "https://docs.skewtape.com/errors#quota_exceeded",
            "request_id": "req_quota",
            "resets_at": "2026-12-01T00:00:00Z",
            "upgrade_url": "https://skewtape.com/pricing",
        }
    }
    api.errors["/v1/venues"] = (429, envelope)
    with pytest.raises(skewtape.QuotaExceededError) as info:
        sk.venues()
    assert sleeps == [], "a quota is not a rate: retrying cannot help before resets_at"
    assert len([r for r in api.requests if r.url.path == "/v1/venues"]) == 1
    err = info.value
    assert err.status == 429 and err.code == "quota_exceeded"
    assert err.resets_at == "2026-12-01T00:00:00Z"
    assert err.upgrade_url == "https://skewtape.com/pricing"
    assert err.retry_after is None
    # A 429 with no envelope at all (a proxy's) is retried as a rate limit.
    api.errors["/v1/fees"] = (429, {})
    with pytest.raises(skewtape.RateLimitError):
        list(sk.fees())
    assert sleeps == [1.0, 1.0, 1.0]


def test_naive_datetimes_are_read_as_utc(sk: skewtape.Skewtape, api: MockAPI) -> None:
    list(sk.fills(event_id="st_evt_00412", since=dt.datetime(2026, 11, 1), until=dt.datetime(2026, 11, 2)))
    p = api.requests[-1].url.params
    assert p["from"].startswith("2026-11-01T00:00:00") and p["from"].endswith(("+00:00", "Z"))
    assert p["to"].startswith("2026-11-02T00:00:00") and p["to"].endswith(("+00:00", "Z"))
    list(sk.markets(venue="kalshi", updated_since=dt.datetime(2026, 11, 1)))
    assert api.requests[-1].url.params["updated_since"].endswith(("+00:00", "Z"))
    list(sk.resolutions(created_since=dt.datetime(2026, 11, 1)))
    assert api.requests[-1].url.params["created_since"].endswith(("+00:00", "Z"))
    list(sk.candles(res="1h", venue="kalshi", market_id="KXKBORFI-26NOV030430SAMKTW-Y", since=dt.datetime(2026, 11, 1)))
    assert api.requests[-1].url.params["from"].endswith(("+00:00", "Z"))
    # An aware one keeps its offset.
    list(sk.fills(event_id="st_evt_00412", since=dt.datetime(2026, 11, 1, tzinfo=dt.timezone(dt.timedelta(hours=2)))))
    assert api.requests[-1].url.params["from"].endswith("+02:00")


def test_a_response_this_version_cannot_read_is_a_skewtape_error(sk: skewtape.Skewtape, api: MockAPI) -> None:
    # A field this version needs is gone. (An enum value it does not name is
    # read: test_unknown_enum.py.)
    event = golden("matched_event")
    del event["members"][0]["venue"]
    api.pages["/v1/matched_events/st_evt_00412"] = [{"_cursor": None, **event}]
    with pytest.raises(skewtape.SkewtapeError, match="cannot read") as info:
        sk.events.get("st_evt_00412")
    assert info.value.status == 200
    assert not isinstance(info.value, (ValueError, KeyError))
    assert "update skewtape" in str(info.value)


def test_a_lookup_rate_limited_429_is_an_authentication_error_raised_at_once(sk: skewtape.Skewtape, api: MockAPI, sleeps: list[float]) -> None:
    # Too many invalid keys from the address: a retry with the same key would
    # only count again, so it is raised at once, as the key's error.
    api.errors["/v1/venues"] = (429, {"error": {"code": "lookup_rate_limited", "message": "Too many invalid API keys from this address.", "docs_url": "https://docs.skewtape.com/errors#lookup_rate_limited", "request_id": "req_lk"}})
    with pytest.raises(skewtape.AuthenticationError) as info:
        sk.venues()
    assert info.value.code == "lookup_rate_limited"
    assert sleeps == [] and len([r for r in api.requests if r.url.path == "/v1/venues"]) == 1


def test_a_429_with_a_code_this_version_does_not_know_is_raised_at_once(sk: skewtape.Skewtape, api: MockAPI, sleeps: list[float]) -> None:
    # One rule in both SDKs: retry a 429 that says rate_limited or says nothing.
    api.errors["/v1/venues"] = (429, {"error": {"code": "slow_down_later", "message": "A new kind of 429.", "docs_url": "", "request_id": "req_new"}})
    with pytest.raises(skewtape.RateLimitError) as info:
        sk.venues()
    assert info.value.code == "slow_down_later"
    assert sleeps == [] and len([r for r in api.requests if r.url.path == "/v1/venues"]) == 1
