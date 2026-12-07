"""The fee port against conformance/fees.json, the vectors tape's own fee
code generates and checks: every synthetic case and every recorded fill."""

from __future__ import annotations

import datetime as dt

import pytest

import skewtape
from conftest import conformance


def _row(case: dict) -> dict:
    return {
        "venue": "conformance",
        "category": "*",
        "effective_from": "2026-01-01T00:00:00Z",
        "formula": case["formula"],
        "rounding": case["rounding"],
        "taker_params": case["taker_params"],
        "maker_rebate_params": case.get("maker_rebate_params", {}),
        "min_fee_micros": case.get("min_fee_micros"),
    }


def test_every_fee_vector() -> None:
    doc = conformance("fees")
    assert len(doc["vectors"]) >= 20
    for case in doc["vectors"]:
        fn = skewtape.maker_fee_raw if case.get("leg") == "maker" else skewtape.taker_fee_raw
        got = fn(_row(case), case["size_raw"], case["notional_raw"], case["decimals"] or 6)
        assert got == case["want_fee_raw"], case["name"]


def test_every_recorded_fill() -> None:
    real = [r for r in conformance("fees")["real_fills"] if r["builder_zero"]]
    assert len(real) >= 10
    for r in real:
        if r["rate_micros"] is None:
            continue
        got = skewtape.taker_fee_raw(_row(r), r["size_raw"], r["notional_raw"], r["decimals"])
        assert got == r["want_fee_raw"] == r["fee_raw"], r["name"]


def test_select_fee_row_by_category_time_and_fallback() -> None:
    rows = [
        {"venue": "polymarket", "category": "nfl_ncaaf", "effective_from": "2026-10-01T00:00:00Z", "effective_to": "2026-11-01T00:00:00Z", "formula": "quadratic", "rounding": "down", "taker_params": {"rate_micros": 30000}, "maker_rebate_params": {}},
        {"venue": "polymarket", "category": "*", "effective_from": "2026-09-01T00:00:00Z", "formula": "zero", "rounding": "none", "taker_params": {}, "maker_rebate_params": {}},
        {"venue": "polymarket", "category": "*", "effective_from": "2026-10-15T00:00:00Z", "formula": "flat_bps", "rounding": "nearest", "taker_params": {"bps": 10}, "maker_rebate_params": {}},
    ]
    at = dt.datetime(2026, 10, 20, tzinfo=dt.timezone.utc)
    assert skewtape.select_fee_row(rows, "polymarket", "nfl_ncaaf", at).category == "nfl_ncaaf"
    after = skewtape.select_fee_row(rows, "polymarket", "nfl_ncaaf", dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc))
    assert after.category == "*" and after.formula == "flat_bps", "effective_to is exclusive; the latest * row in force"
    assert skewtape.select_fee_row(rows, "polymarket", None, dt.datetime(2026, 9, 2, tzinfo=dt.timezone.utc)).formula == "zero"
    assert skewtape.select_fee_row(rows, "kalshi", "quadratic:1", at) is None
    assert skewtape.select_fee_row(rows, "polymarket", "nfl_ncaaf", dt.datetime(2026, 8, 1, tzinfo=dt.timezone.utc)) is None


def test_select_fee_row_joined_names() -> None:
    def row(category: str, rate: int, start: str, end: str | None = None, share: int = 250000) -> dict:
        return {"venue": "polymarket", "category": category, "effective_from": start, "effective_to": end, "formula": "quadratic", "rounding": "down",
                "taker_params": {"rate_micros": rate, "round_step_micros": 10}, "maker_rebate_params": {"rebate_share_micros": share}}

    rows = [row("a", 40000, "2026-10-01T00:00:00Z"), row("b", 40000, "2026-10-05T00:00:00Z", "2026-11-01T00:00:00Z"), row("c", 50000, "2026-10-01T00:00:00Z"),
            row("d", 40000, "2026-10-01T00:00:00Z", share=200000), {**row("*", 0, "2026-09-01T00:00:00Z"), "formula": "zero", "taker_params": {}},
            *({**row(name, 70000, "2026-10-01T00:00:00Z"), "venue": "other"} for name in ("a", "b", "*"))]
    at = dt.datetime(2026, 10, 20, tzinfo=dt.timezone.utc)
    got = skewtape.select_fee_row(rows, "polymarket", "a|b", at)
    assert got is not None and got.category == "a|b" and got.taker_params["rate_micros"] == 40000
    assert got.effective_from == dt.datetime(2026, 10, 5, tzinfo=dt.timezone.utc) and got.effective_to == dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc)
    reversed_names = skewtape.select_fee_row(rows, "polymarket", "b|a", at)
    assert (reversed_names.effective_from, reversed_names.effective_to) == (got.effective_from, got.effective_to)
    assert skewtape.select_fee_row(rows, "polymarket", "a|b", dt.datetime(2026, 10, 2, tzinfo=dt.timezone.utc)) is None, "before b starts"
    assert skewtape.select_fee_row(rows, "polymarket", "a|b", dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc)) is None, "b ended"
    assert skewtape.select_fee_row(rows, "polymarket", "a|c", at) is None, "another rate"
    assert skewtape.select_fee_row(rows, "polymarket", "a|d", at) is None, "another rebate share"
    assert skewtape.select_fee_row(rows, "polymarket", "a|none", at) is None, "a name with no row"
    assert skewtape.select_fee_row(rows, "other", "a|b", at).category == "*", "joined names are Polymarket's: another venue's key has no row of its name"


def test_fee_errors() -> None:
    row = {"venue": "v", "category": "*", "effective_from": "2026-01-01T00:00:00Z", "formula": "quadratic", "rounding": "down", "taker_params": {"rate_micros": 70000}, "maker_rebate_params": {}}
    with pytest.raises(skewtape.FeeError):
        skewtape.taker_fee_raw(row, 0, 0, 6)
    with pytest.raises(skewtape.FeeError):
        skewtape.taker_fee_raw(row, 10, 11, 6)
    with pytest.raises(skewtape.FeeError):
        skewtape.taker_fee_raw(dict(row, formula="cubic"), 10, 5, 6)
    with pytest.raises(skewtape.FeeError):
        skewtape.taker_fee_raw(dict(row, rounding="sideways"), 10, 5, 6)
    with pytest.raises(skewtape.FeeError):
        skewtape.taker_fee_raw(dict(row, taker_params={}), 10, 5, 6)
    with pytest.raises(skewtape.FeeError):
        skewtape.taker_fee_raw(dict(row, rounding="none"), 3, 1, 6)
    with pytest.raises(skewtape.FeeError):
        skewtape.taker_fee_raw(dict(row, taker_params={"rate_micros": 70000, "round_step_micros": 3}), 10, 5, 4)
    with pytest.raises(skewtape.FeeError, match="min_price needs rate_micros"):
        skewtape.taker_fee_raw(dict(row, formula="min_price", taker_params={}), 10, 5, 6)
    with pytest.raises(skewtape.FeeError, match="rate_micros must be >= 0"):
        skewtape.taker_fee_raw(dict(row, formula="min_price", taker_params={"rate_micros": -1}), 10, 5, 6)
    with pytest.raises(skewtape.FeeError, match="notional_quadratic needs rate_micros"):
        skewtape.taker_fee_raw(dict(row, formula="notional_quadratic", taker_params={}), 10, 5, 6)
    with pytest.raises(skewtape.FeeError, match="rate_micros must be >= 0"):
        skewtape.taker_fee_raw(dict(row, formula="notional_quadratic", taker_params={"rate_micros": -1}), 10, 5, 6)
    with pytest.raises(skewtape.FeeError, match="cent_bucket_bps needs peak_bps"):
        skewtape.taker_fee_raw(dict(row, formula="cent_bucket_bps", taker_params={}), 10, 5, 6)
    with pytest.raises(skewtape.FeeError, match="peak_bps must be >= 0"):
        skewtape.taker_fee_raw(dict(row, formula="cent_bucket_bps", taker_params={"peak_bps": -1}), 10, 5, 6)
    assert skewtape.maker_fee_raw(row, 10_000_000, 5_000_000, 6) == 0, "no maker rate: no maker fee"
