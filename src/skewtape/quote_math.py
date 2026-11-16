"""The arithmetic of sk.quote: the port of tape's internal/quote and the taker
fee formulas of internal/fees, in integers. It reads no book and calls no
host; skewtape.quote assembles its input from the quote context and the books
it read. conformance/quote.json (mirrored to testdata/quote_conformance.json)
holds the vectors both SDKs pass.

Units: prices in micro-dollars per contract (0 to 1,000,000), sizes in
micro-contracts (1,000,000 a contract), money in micro-dollars. Fees are
computed at 6 decimals for every venue.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any

from .errors import SkewtapeError
from .fees import FeeError, exact_fee, taker_fee_of

MICRO = 1_000_000
MICRO_DECIMALS = 6

SIDE_BUY = "buy"
SIDE_SELL = "sell"

FEE_OK = "ok"
FEE_NO_ROW = "no_row"
FEE_MASKED = "masked"
FEE_BLOCKED = "blocked"

FEE_PER_ORDER = "order"
FEE_PER_LEVEL = "level"

PLAN_VENUE = "venue"
PLAN_SPLIT = "split"
PLAN_NONE = "none"

SKIP_UNREACHABLE = "venue_unreachable"
SKIP_BLOCKED = "blocked"

CODE_RULE_MISMATCH = "rule_mismatch"
CODE_VENUE_UNREACHABLE = "venue_unreachable"
CODE_INVALID_INPUT = "invalid_input"


class QuoteError(SkewtapeError):
    """A quote that cannot be given; code is rule_mismatch, venue_unreachable
    or invalid_input, as conformance/quote.json names them, and detail the
    rule note, the venues and why, or what is invalid."""

    error_code = ""

    def __init__(self, detail: str):
        # str(err) is the detail with the code after it, as for every SkewtapeError.
        super().__init__(detail or self.error_code, code=self.error_code)
        self.detail = detail


class RuleMismatchError(QuoteError):
    """The members do not resolve alike (resolution_equal is false) and the
    caller did not allow it; detail is the rule note."""

    error_code = CODE_RULE_MISMATCH


class VenueUnreachableError(QuoteError):
    """No member's book could be read; detail names each venue and why."""

    error_code = CODE_VENUE_UNREACHABLE


class InvalidQuoteInputError(QuoteError):
    """A side, size, level or member that breaks the input's rules."""

    error_code = CODE_INVALID_INPUT


@dataclass(frozen=True)
class Level:
    """One price level of a book side."""

    price_micros: int
    size_micro: int


@dataclass
class Book:
    """The side of a member's book the order takes (asks for a buy, bids for a
    sell), in any order, with the venue's minimum order and size step (0 for
    none)."""

    levels: list[Level] = field(default_factory=list)
    min_size_micro: int = 0
    size_step_micro: int = 0


@dataclass
class FeeSchedule:
    """The part of a fee row a quote computes with."""

    formula: str
    rounding: str
    taker_params: dict[str, int] = field(default_factory=dict)
    min_fee_micros: int | None = None


@dataclass
class Member:
    """One member of the quote with the book read for its outcome's token;
    book None when the venue could not be reached, unreachable saying why."""

    venue: str
    market_id: str
    token_id: str
    fee_status: str
    fee_per: str
    fee: FeeSchedule | None = None
    book: Book | None = None
    blocked: bool = False
    unreachable: str = ""


@dataclass
class QuoteInput:
    event_id: str
    side: str
    size_micro: int
    resolution_equal: bool
    rule_note: str
    members: list[Member]
    allow_rule_mismatch: bool = False


@dataclass
class Leg:
    """One venue's share of a plan, walked on its book."""

    venue: str
    market_id: str
    token_id: str
    size_micro: int = 0
    notional_micros: int = 0
    fee_micros: int = 0
    net_micros: int = 0
    avg_price_micros: int = 0
    net_avg_price_micros: int = 0
    fee_status: str = ""


@dataclass
class VenueQuote(Leg):
    """One reachable member alone: its depth on the side and what the size
    would fill there."""

    depth_micro: int = 0


@dataclass
class Skip:
    venue: str
    market_id: str
    reason: str
    detail: str = ""


@dataclass
class QuoteResult:
    """The best plan (venue, split or none), its totals and legs, every
    reachable member alone, the members left out and the warnings. A quote
    places nothing."""

    event_id: str
    side: str
    size_micro: int
    plan: str = PLAN_NONE
    filled_micro: int = 0
    notional_micros: int = 0
    fee_micros: int = 0
    net_micros: int = 0
    avg_price_micros: int = 0
    net_avg_price_micros: int = 0
    legs: list[Leg] = field(default_factory=list)
    venues: list[VenueQuote] = field(default_factory=list)
    skipped: list[Skip] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# The fee formulas (tape internal/fees).


# The fee formulas: skewtape.fees, the one port of tape's internal/fees that
# the backtest uses too, at 6 decimals (micro-contracts and micro-dollars).
# Its FeeError is this module's InvalidQuoteInputError.


def exact_taker_fee(fee: FeeSchedule, size: int, notional: int) -> Fraction:
    """The taker fee of fee's formula for size micro-contracts against
    notional micro-dollars, exact, before rounding and any minimum."""
    if size <= 0:
        raise InvalidQuoteInputError("a fee needs a positive size")
    if notional < 0 or notional > size:
        raise InvalidQuoteInputError("a fee's notional is out of range")
    try:
        return exact_fee(fee.formula, fee.taker_params, size, notional)
    except FeeError as err:
        raise InvalidQuoteInputError(str(err.message)) from err


def compute_taker_fee(fee: FeeSchedule, size: int, notional: int) -> int:
    """The taker fee in micro-dollars: the exact fee rounded by the row to its
    round_step_micros (1 when absent), then raised to min_fee_micros when it is
    positive and below it (a rounded zero stays zero)."""
    if size <= 0:
        raise InvalidQuoteInputError("a fee needs a positive size")
    if notional < 0 or notional > size:
        raise InvalidQuoteInputError("a fee's notional is out of range")
    try:
        return taker_fee_of(fee.formula, fee.rounding, fee.taker_params, fee.min_fee_micros, size, notional, MICRO_DECIMALS)
    except FeeError as err:
        raise InvalidQuoteInputError(str(err.message)) from err


# The quote (tape internal/quote.Quote).


@dataclass
class _Quotable:
    idx: int
    m: Member
    levels: list[Level]
    depth: int
    fee: FeeSchedule | None


def compute_quote(q: QuoteInput) -> QuoteResult:
    """The best plan for q, as tape's internal/quote.Quote computes it:

    1. A side other than buy or sell, a size of 0 or less, a level priced
       outside 0 to 1,000,000 or sized 0 or less, or a member with an unknown
       fee status or basis raises InvalidQuoteInputError.
    2. resolution_equal false raises RuleMismatchError with the rule note,
       unless allow_rule_mismatch; then the result warns.
    3. A blocked member is skipped, and so is one with no book
       (venue_unreachable, with its reason); none left and one unreachable
       raises VenueUnreachableError naming each.
    4. Each leg's notional is the exact sum of size x price rounded once (up
       for a buy, down for a sell); its fee is the row's on the leg's totals
       (fee_per order) or on each level's fill (level). A fee status other
       than ok has no fee to count: unknown, never zero. When a member whose
       fee is known can fill some of the size alone, a fee-unknown member is
       left out of the split and the best plan (a price before fees is never
       compared with one after them), still quoted alone in venues before
       fees, and warns fee_unknown; otherwise the members are compared before
       fees and the warning says no fee is counted.
    5. Each member alone fills the size or its depth, cut to its size step,
       nothing under its minimum; every reachable member is in venues.
    6. The split ranks every level by price plus the exact fee of one
       contract (minus it for a sell), takes them in order, cuts each share
       to its step and leaves out a member under its minimum.
    7. The best plan fills the most, then nets the least (buy) or the most
       (sell), then has the fewer legs; a partial fill warns.
    """
    _validate(q)
    if not q.resolution_equal and not q.allow_rule_mismatch:
        raise RuleMismatchError(q.rule_note)
    res = QuoteResult(event_id=q.event_id, side=q.side, size_micro=q.size_micro)
    if not q.resolution_equal:
        res.warnings.append("rule_mismatch: " + q.rule_note)
    quotable: list[_Quotable] = []
    unreachable: list[str] = []
    for i, m in enumerate(q.members):
        if m.blocked or m.fee_status == FEE_BLOCKED:
            res.skipped.append(Skip(m.venue, m.market_id, SKIP_BLOCKED))
        elif m.book is None:
            res.skipped.append(Skip(m.venue, m.market_id, SKIP_UNREACHABLE, m.unreachable))
            unreachable.append(f"{m.venue} ({m.unreachable})" if m.unreachable else m.venue)
        else:
            levels = _sort_levels(m.book.levels, q.side)
            fee = m.fee if m.fee_status == FEE_OK else None
            quotable.append(_Quotable(i, m, levels, sum(l.size_micro for l in levels), fee))
    if not quotable:
        if unreachable:
            raise VenueUnreachableError("; ".join(unreachable))
        return res

    # A fee is compared only with fees: when a member whose fee is known can
    # fill some of the size alone, the plans leave out the members whose fee
    # is unknown (step 4).
    fee_known = any(qm.fee is not None and _fit(qm, min(q.size_micro, qm.depth)) > 0 for qm in quotable)
    planned: list[_Quotable] = []
    plans: list[list[Leg]] = []
    left_out = False
    for qm in quotable:
        alloc = _fit(qm, min(q.size_micro, qm.depth))
        leg = _walk(qm, alloc, q.side)
        res.venues.append(VenueQuote(**vars(leg), depth_micro=qm.depth))
        if qm.fee is None and fee_known:
            res.warnings.append(f"fee_unknown: {qm.m.venue} ({qm.m.fee_status}): its fee is unknown, so it is left out of the plan; venues shows it alone, before fees")
            # The partial line names the venues left out only when one of
            # them could have filled some of the size.
            if alloc > 0:
                left_out = True
            continue
        if qm.fee is None:
            res.warnings.append(f"fee_unknown: {qm.m.venue} ({qm.m.fee_status}): its fee is not counted")
        planned.append(qm)
        if alloc > 0:
            plans.append([leg])
    split = _split_plan(planned, q)
    if len(split) > 1:
        plans.append(split)
    best = _best_plan(plans, q.side)
    if best is None:
        res.warnings.append(f"partial: the books hold 0 of {q.size_micro} micro-contracts on this side")
        return res
    res.legs = best
    for leg in best:
        res.filled_micro += leg.size_micro
        res.notional_micros += leg.notional_micros
        res.fee_micros += leg.fee_micros
        res.net_micros += leg.net_micros
    res.avg_price_micros = _per_contract(res.notional_micros, res.filled_micro, q.side)
    res.net_avg_price_micros = _per_contract(res.net_micros, res.filled_micro, q.side)
    res.plan = PLAN_SPLIT if len(best) > 1 else PLAN_VENUE
    if res.filled_micro < q.size_micro and left_out:
        res.warnings.append(f"partial: the plan fills {res.filled_micro} of {q.size_micro} micro-contracts on this side, without the venues whose fee is unknown")
    elif res.filled_micro < q.size_micro:
        res.warnings.append(f"partial: the books hold {res.filled_micro} of {q.size_micro} micro-contracts on this side")
    return res


def _validate(q: QuoteInput) -> None:
    if q.side not in (SIDE_BUY, SIDE_SELL):
        raise InvalidQuoteInputError(f"side {q.side!r} is neither buy nor sell")
    if q.size_micro <= 0:
        raise InvalidQuoteInputError(f"size {q.size_micro} is not positive")
    for m in q.members:
        if m.fee_status == FEE_OK:
            if m.fee is None:
                raise InvalidQuoteInputError(f"{m.venue}: fee status ok with no fee row")
        elif m.fee_status not in (FEE_NO_ROW, FEE_MASKED, FEE_BLOCKED):
            raise InvalidQuoteInputError(f"{m.venue}: fee status {m.fee_status!r}")
        if m.fee_per not in (FEE_PER_ORDER, FEE_PER_LEVEL):
            raise InvalidQuoteInputError(f"{m.venue}: fee basis {m.fee_per!r}")
        if m.book is None:
            continue
        if m.book.min_size_micro < 0 or m.book.size_step_micro < 0:
            raise InvalidQuoteInputError(f"{m.venue}: a negative minimum or step")
        for lv in m.book.levels:
            if lv.price_micros < 0 or lv.price_micros > MICRO or lv.size_micro <= 0:
                raise InvalidQuoteInputError(f"{m.venue}: level {lv.size_micro} at {lv.price_micros}")


def _sort_levels(levels: list[Level], side: str) -> list[Level]:
    # Stable: equal prices keep their order, as in Go's SortStableFunc.
    return sorted(levels, key=lambda lv: lv.price_micros, reverse=False) if side == SIDE_BUY else _sorted_desc(levels)


def _sorted_desc(levels: list[Level]) -> list[Level]:
    # sorted(reverse=True) keeps equal items in their order too.
    return sorted(levels, key=lambda lv: lv.price_micros, reverse=True)


def _fit(qm: _Quotable, size: int) -> int:
    book = qm.m.book
    assert book is not None
    if book.size_step_micro > 1:
        size -= size % book.size_step_micro
    if size < book.min_size_micro:
        return 0
    return size


def _div_round(num: int, den: int, up: bool) -> int:
    q, r = divmod(num, den)  # den > 0: q is the floor
    if up and r:
        q += 1
    return q


def _per_contract(amount: int, size: int, side: str) -> int:
    if size == 0:
        return 0
    return _div_round(amount * MICRO, size, side == SIDE_BUY)


def _walk(qm: _Quotable, size: int, side: str) -> Leg:
    leg = Leg(qm.m.venue, qm.m.market_id, qm.m.token_id, size_micro=size, fee_status=qm.m.fee_status)
    if size == 0:
        return leg
    takes: list[tuple[int, int]] = []
    left = size
    for lv in qm.levels:
        if left == 0:
            break
        t = min(left, lv.size_micro)
        takes.append((t, lv.price_micros))
        left -= t
    up = side == SIDE_BUY
    leg.notional_micros = _div_round(sum(t * p for t, p in takes), MICRO, up)
    if qm.fee is not None:
        if qm.m.fee_per == FEE_PER_ORDER:
            leg.fee_micros = compute_taker_fee(qm.fee, size, leg.notional_micros)
        else:
            for t, p in takes:
                leg.fee_micros += compute_taker_fee(qm.fee, t, _div_round(t * p, MICRO, up))
    leg.net_micros = leg.notional_micros + leg.fee_micros if up else leg.notional_micros - leg.fee_micros
    leg.avg_price_micros = _per_contract(leg.notional_micros, size, side)
    leg.net_avg_price_micros = _per_contract(leg.net_micros, size, side)
    return leg


def _rank(quotable: list[_Quotable], excluded: set[int], q: QuoteInput) -> list[int]:
    ranked: list[tuple[Fraction, int, int, Level]] = []
    for i, qm in enumerate(quotable):
        if i in excluded:
            continue
        for lv in qm.levels:
            key = Fraction(lv.price_micros)
            if qm.fee is not None:
                f = exact_taker_fee(qm.fee, MICRO, lv.price_micros)
                key = key + f if q.side == SIDE_BUY else key - f
            ranked.append((key, i, len(ranked), lv))

    buy = q.side == SIDE_BUY

    def order(r: tuple[Fraction, int, int, Level]) -> tuple[Fraction, int, int, int]:
        key, i, seq, lv = r
        # Best net first; ties to the earlier member, then the better price,
        # then the order the levels were taken in (a stable sort).
        return (key if buy else -key, i, lv.price_micros if buy else -lv.price_micros, seq)

    alloc = [0] * len(quotable)
    left = q.size_micro
    for _, i, _, lv in sorted(ranked, key=order):
        if left == 0:
            break
        t = min(left, lv.size_micro)
        alloc[i] += t
        left -= t
    return alloc


def _split_plan(quotable: list[_Quotable], q: QuoteInput) -> list[Leg]:
    excluded: set[int] = set()
    for _ in quotable:
        alloc = _rank(quotable, excluded, q)
        again = False
        for i, a in enumerate(alloc):
            if a > 0 and _fit(quotable[i], a) == 0:
                excluded.add(i)
                again = True
        if again:
            continue
        legs: list[Leg] = []
        for i, a in enumerate(alloc):
            a = _fit(quotable[i], a)
            if a == 0:
                continue
            legs.append(_walk(quotable[i], a, q.side))
        return legs
    return []


def _best_plan(plans: list[list[Leg]], side: str) -> list[Leg] | None:
    best: list[Leg] | None = None
    best_filled = best_net = 0
    for p in plans:
        filled = sum(leg.size_micro for leg in p)
        net = sum(leg.net_micros for leg in p)
        if filled == 0:
            continue
        better = best is None or filled > best_filled
        if not better and filled == best_filled:
            if (side == SIDE_BUY and net < best_net) or (side == SIDE_SELL and net > best_net):
                better = True
            elif net == best_net:
                better = len(p) < len(best or [])
        if better:
            best, best_filled, best_net = p, filled, net
    return best


# JSON, in conformance/quote.json's shape.


def input_from_dict(d: dict[str, Any]) -> QuoteInput:
    """A QuoteInput from the JSON a conformance vector carries."""
    members = []
    for m in d.get("members") or []:
        fee = m.get("fee")
        book = m.get("book")
        members.append(
            Member(
                venue=m["venue"],
                market_id=m["market_id"],
                token_id=m["token_id"],
                fee_status=m["fee_status"],
                fee_per=m["fee_per"],
                fee=None
                if fee is None
                else FeeSchedule(fee["formula"], fee["rounding"], dict(fee.get("taker_params") or {}), fee.get("min_fee_micros")),
                book=None
                if book is None
                else Book(
                    [Level(lv["price_micros"], lv["size_micro"]) for lv in book.get("levels") or []],
                    book.get("min_size_micro", 0),
                    book.get("size_step_micro", 0),
                ),
                blocked=m.get("blocked", False),
                unreachable=m.get("unreachable", ""),
            )
        )
    return QuoteInput(
        event_id=d["event_id"],
        side=d["side"],
        size_micro=d["size_micro"],
        resolution_equal=d["resolution_equal"],
        rule_note=d["rule_note"],
        members=members,
        allow_rule_mismatch=d.get("allow_rule_mismatch", False),
    )


def _leg_dict(leg: Leg) -> dict[str, Any]:
    return {
        "venue": leg.venue,
        "market_id": leg.market_id,
        "token_id": leg.token_id,
        "size_micro": leg.size_micro,
        "notional_micros": leg.notional_micros,
        "fee_micros": leg.fee_micros,
        "net_micros": leg.net_micros,
        "avg_price_micros": leg.avg_price_micros,
        "net_avg_price_micros": leg.net_avg_price_micros,
        "fee_status": leg.fee_status,
    }


def result_to_dict(r: QuoteResult) -> dict[str, Any]:
    """r as conformance/quote.json writes a result."""
    skipped = []
    for s in r.skipped:
        d = {"venue": s.venue, "market_id": s.market_id, "reason": s.reason}
        if s.detail:
            d["detail"] = s.detail
        skipped.append(d)
    return {
        "event_id": r.event_id,
        "side": r.side,
        "size_micro": r.size_micro,
        "plan": r.plan,
        "filled_micro": r.filled_micro,
        "notional_micros": r.notional_micros,
        "fee_micros": r.fee_micros,
        "net_micros": r.net_micros,
        "avg_price_micros": r.avg_price_micros,
        "net_avg_price_micros": r.net_avg_price_micros,
        "legs": [_leg_dict(leg) for leg in r.legs],
        "venues": [{"depth_micro": v.depth_micro, **_leg_dict(v)} for v in r.venues],
        "skipped": skipped,
        "warnings": list(r.warnings),
    }
