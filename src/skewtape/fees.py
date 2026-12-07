"""Fees from the schedule: the row in force for a fill and the fee it gives,
exactly as Skewtape computes them (tape's internal/fees, docs.skewtape.com/fees).

The fee is kept as an exact fraction until it is rounded, as the row says, to a
step given in millionths of a dollar; a minimum, when the row has one, raises a
fee that is above zero after rounding. conformance/fees.json pins every case,
and this module's tests run all of it.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from fractions import Fraction
from typing import Any

from .errors import SkewtapeError

MICROS_PER_UNIT = 1_000_000
COLLATERAL_MICROS_DECIMALS = 6
"""round_step_micros and min_fee_micros are millionths of a dollar: at 6
decimals one is 1 raw unit, at 8 decimals 100."""
FALLBACK_CATEGORY = "*"
JOINED_VENUE, JOINED_SEPARATOR = "polymarket", "|"
"""A Polymarket fee_category joins several rows' names ("finance|mentions")
when those rows charge alike and the venue's data does not say which is the
market's."""

FORMULAS = ("quadratic", "complement", "flat_bps", "min_price", "notional_quadratic", "cent_bucket_bps", "zero")
ROUNDINGS = ("none", "up", "down", "nearest")


class FeeError(SkewtapeError):
    """A fee that cannot be computed: an unknown formula or rounding, a missing
    parameter, a size or notional out of range, a step the decimals cannot
    hold."""


def _time(value: Any) -> dt.datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, dt.datetime):
        return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)
    if isinstance(value, str):
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)
    raise FeeError(f"{value!r} is not a time")


def _plain(value: Any) -> Any:
    """A generated model (to_dict) or an enum (value) as plain data."""
    if hasattr(value, "to_dict"):
        return value.to_dict()
    return getattr(value, "value", value)


def _int_map(value: Any) -> dict[str, int]:
    value = _plain(value)
    if value is None:
        return {}
    if hasattr(value, "additional_properties"):
        value = value.additional_properties
    return {str(k): int(v) for k, v in dict(value).items()}


@dataclass(frozen=True)
class FeeRow:
    """One row of the fee schedule (GET /v1/fees): which venue and category it
    covers, when it is in force, the formula, its parameters and rounding."""

    venue: str
    category: str
    effective_from: dt.datetime
    formula: str
    rounding: str
    taker_params: dict[str, int] = field(default_factory=dict)
    maker_rebate_params: dict[str, int] = field(default_factory=dict)
    min_fee_micros: int | None = None
    effective_to: dt.datetime | None = None
    source_url: str | None = None

    @classmethod
    def of(cls, row: Any) -> FeeRow:
        """A FeeRow from a FeeRow, the generated Fee model or the API's JSON."""
        if isinstance(row, FeeRow):
            return row
        data = _plain(row)
        if not isinstance(data, Mapping):
            raise FeeError(f"{row!r} is not a fee row")
        effective_from = _time(data.get("effective_from"))
        if effective_from is None:
            raise FeeError("a fee row needs effective_from")
        min_fee = _plain(data.get("min_fee_micros"))
        return cls(
            venue=str(data["venue"]),
            category=str(data["category"]),
            effective_from=effective_from,
            effective_to=_time(_plain(data.get("effective_to"))),
            formula=str(_plain(data["formula"])),
            rounding=str(_plain(data["rounding"])),
            taker_params=_int_map(data.get("taker_params")),
            maker_rebate_params=_int_map(data.get("maker_rebate_params")),
            min_fee_micros=None if min_fee is None or min_fee == "" else int(min_fee),
            source_url=_plain(data.get("source_url")),
        )

    def in_force(self, at: dt.datetime) -> bool:
        return self.effective_from <= at and (self.effective_to is None or at < self.effective_to)


def micros_to_raw(micros: int, decimals: int) -> int:
    """A millionth-of-a-dollar amount in raw units at decimals."""
    if decimals < 0 or decimals > 18:
        raise FeeError(f"decimals {decimals} out of range")
    if decimals >= COLLATERAL_MICROS_DECIMALS:
        return micros * 10 ** (decimals - COLLATERAL_MICROS_DECIMALS)
    factor = 10 ** (COLLATERAL_MICROS_DECIMALS - decimals)
    if micros % factor:
        raise FeeError(f"{micros} micros is not representable at {decimals} decimals")
    return micros // factor


def exact_fee(formula: str, params: Mapping[str, int], size_raw: int, notional_raw: int) -> Fraction:
    """A fee formula's value for size_raw shares against notional_raw
    collateral (any one unit for both), exact, before rounding and any
    minimum: the one port of tape's internal/fees formulas, which
    taker_fee_raw and sk.quote both use."""
    if formula == "quadratic":
        if "rate_micros" not in params:
            raise FeeError("quadratic needs rate_micros")
        rate = params["rate_micros"]
        if rate < 0:
            raise FeeError("rate_micros must be >= 0")
        if rate == 0 or notional_raw == 0 or notional_raw == size_raw:
            return Fraction(0)
        return Fraction(rate * notional_raw * (size_raw - notional_raw), size_raw * MICROS_PER_UNIT)
    if formula == "complement":
        if "rate_micros" not in params:
            raise FeeError("complement needs rate_micros")
        rate = params["rate_micros"]
        if rate < 0:
            raise FeeError("rate_micros must be >= 0")
        return Fraction(rate * (size_raw - notional_raw), MICROS_PER_UNIT)
    if formula == "flat_bps":
        if "bps" not in params:
            raise FeeError("flat_bps needs bps")
        bps = params["bps"]
        if bps < 0:
            raise FeeError("bps must be >= 0")
        return Fraction(notional_raw * bps, 10_000)
    if formula == "min_price":
        # rate x size x min(p, 1 - p): the fee on the cheaper side's price (predict.fun).
        if "rate_micros" not in params:
            raise FeeError("min_price needs rate_micros")
        rate = params["rate_micros"]
        if rate < 0:
            raise FeeError("rate_micros must be >= 0")
        return Fraction(rate * min(notional_raw, size_raw - notional_raw), MICROS_PER_UNIT)
    if formula == "notional_quadratic":
        # rate x notional x p x (1 - p): the quadratic curve on the notional (Opinion).
        if "rate_micros" not in params:
            raise FeeError("notional_quadratic needs rate_micros")
        rate = params["rate_micros"]
        if rate < 0:
            raise FeeError("rate_micros must be >= 0")
        if rate == 0 or notional_raw == 0 or notional_raw == size_raw:
            return Fraction(0)
        return Fraction(
            rate * notional_raw * notional_raw * (size_raw - notional_raw), size_raw * size_raw * MICROS_PER_UNIT
        )
    if formula == "cent_bucket_bps":
        # notional x whole basis points of the price's cent bucket i: peak x min(i, 100 - i) / 50,
        # cut down (Myriad's order book). i is the price in cents, to the nearest cent, a half cent up.
        if "peak_bps" not in params:
            raise FeeError("cent_bucket_bps needs peak_bps")
        peak = params["peak_bps"]
        if peak < 0:
            raise FeeError("peak_bps must be >= 0")
        bucket = (200 * notional_raw + size_raw) // (2 * size_raw)
        bps = peak * max(min(bucket, 100 - bucket), 0) // 50
        return Fraction(notional_raw * bps, 10_000)
    if formula == "zero":
        return Fraction(0)
    raise FeeError(f"unknown formula {formula!r}")


def _round(exact: Fraction, mode: str, step: int) -> int:
    if exact < 0:
        raise FeeError("negative fee")
    step = step if step > 0 else 1
    if mode == "none":
        if exact.denominator != 1:
            raise FeeError("rounding none needs an integer fee")
        return exact.numerator
    if mode not in ("down", "up", "nearest"):
        raise FeeError(f"unknown rounding {mode!r}")
    num, den = exact.numerator, exact.denominator * step
    q, r = divmod(num, den)
    if mode == "up" and r:
        q += 1
    elif mode == "nearest" and 2 * r >= den:
        q += 1
    return q * step


def taker_fee_raw(row: Any, size_raw: int, notional_raw: int, decimals: int) -> int:
    """The taker fee in raw units for size_raw shares against notional_raw
    collateral, both at decimals, under row: the formula exactly, rounded to
    round_step_micros (1 raw unit without one), then raised to min_fee_micros
    when it is above zero and below it."""
    row = FeeRow.of(row)
    return taker_fee_of(row.formula, row.rounding, row.taker_params, row.min_fee_micros, size_raw, notional_raw, decimals)


def taker_fee_of(
    formula: str, rounding: str, taker_params: Mapping[str, int], min_fee_micros: int | None, size_raw: int, notional_raw: int, decimals: int
) -> int:
    """taker_fee_raw over a fee's terms alone (formula, rounding, parameters,
    minimum), for callers that hold no whole row: sk.quote computes its fees
    with it at 6 decimals."""
    if size_raw <= 0:
        raise FeeError("size_raw must be positive")
    if notional_raw < 0 or notional_raw > size_raw:
        raise FeeError("notional_raw must be between 0 and size_raw")
    exact = exact_fee(formula, taker_params, size_raw, notional_raw)
    step = taker_params.get("round_step_micros", 0)
    rounded = _round(exact, rounding, micros_to_raw(step, decimals) if step > 0 else 1)
    if min_fee_micros is not None and rounded > 0:
        rounded = max(rounded, micros_to_raw(min_fee_micros, decimals))
    return rounded


def maker_fee_raw(row: Any, size_raw: int, notional_raw: int, decimals: int) -> int:
    """The maker's fee on venues that charge makers (maker_fee_rate_micros in
    maker_rebate_params, quadratic, with the row's rounding and step); zero
    elsewhere. A rebate share is data about the venue, not a fee, and is not
    applied."""
    row = FeeRow.of(row)
    rate = row.maker_rebate_params.get("maker_fee_rate_micros", 0)
    if not rate:
        return 0
    params = {"rate_micros": rate}
    if "round_step_micros" in row.taker_params:
        params["round_step_micros"] = row.taker_params["round_step_micros"]
    maker = FeeRow(
        venue=row.venue,
        category=row.category,
        effective_from=row.effective_from,
        formula="quadratic",
        rounding=row.rounding,
        taker_params=params,
        min_fee_micros=row.min_fee_micros,
    )
    return taker_fee_raw(maker, size_raw, notional_raw, decimals)


def select_fee_row(rows: Iterable[Any], venue: str, category: str | None, at: dt.datetime) -> FeeRow | None:
    """The row in force for a fill of venue at time at: the market's
    fee_category if a row has it, else the row with category *; of several,
    the latest effective_from. A Polymarket fee_category that joins names
    ("finance|mentions") gives the terms its rows share, under the joined
    name, while every one of them is in force and charges alike, and never
    the * row. None when no row applies."""
    at = _time(at) or at
    candidates = [r for r in map(FeeRow.of, rows) if r.venue == venue]
    if venue == JOINED_VENUE and category and JOINED_SEPARATOR in category:
        return _joined_row(candidates, category, at)
    for wanted in ([category] if category and category != FALLBACK_CATEGORY else []) + [FALLBACK_CATEGORY]:
        best = _in_force(candidates, wanted, at)
        if best is not None:
            return best
    return None


def _in_force(candidates: list[FeeRow], category: str, at: dt.datetime) -> FeeRow | None:
    best: FeeRow | None = None
    for r in candidates:
        if r.category == category and r.in_force(at) and (best is None or r.effective_from > best.effective_from):
            best = r
    return best


def _joined_row(candidates: list[FeeRow], key: str, at: dt.datetime) -> FeeRow | None:
    rows = [_in_force(candidates, name, at) for name in key.split(JOINED_SEPARATOR)]
    first = rows[0]
    if first is None:
        return None
    start, end = first.effective_from, first.effective_to
    for r in rows[1:]:
        if r is None or _terms(r) != _terms(first):
            return None
        start = max(start, r.effective_from)
        if r.effective_to is not None and (end is None or r.effective_to < end):
            end = r.effective_to
    return replace(first, category=key, effective_from=start, effective_to=end)


def _terms(r: FeeRow) -> tuple[Any, ...]:
    """What a row charges by: everything but its name, period and source."""
    return r.formula, r.rounding, r.taker_params, r.maker_rebate_params, r.min_fee_micros


__all__ = [
    "COLLATERAL_MICROS_DECIMALS",
    "FALLBACK_CATEGORY",
    "FeeError",
    "FeeRow",
    "maker_fee_raw",
    "micros_to_raw",
    "select_fee_row",
    "taker_fee_raw",
]
