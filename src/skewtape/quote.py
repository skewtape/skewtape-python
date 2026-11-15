"""sk.quote(event_id, outcome=..., side=..., size=...): the best venue, or split
across venues, to take a size of one outcome of a matched event once each
venue's taker fee is counted. It places nothing.

One call to Skewtape (GET /v1/quote-context/{event_id}, a metered data call)
gives the members, their tokens, outcome maps and fee rows; the books are read
from each venue, from this machine, with a plain HTTP client that never
carries the Skewtape key. A venue that cannot be reached is left out and
named (venue_unreachable); nothing routes around a block. The arithmetic is
skewtape.quote_math, which passes tape's conformance vectors.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

import httpx

from ._generated.api.data import get_quote_context
from ._generated.models import QuoteContext, QuoteContextMember
from .kalshi import Kalshi, KalshiError
from .quote_math import (
    FEE_BLOCKED,
    MICRO,
    SIDE_BUY,
    SIDE_SELL,
    Book,
    FeeSchedule,
    InvalidQuoteInputError,
    Level,
    Member,
    QuoteInput,
    QuoteResult,
    RuleMismatchError,
    compute_quote,
)
from .version import __version__

if TYPE_CHECKING:
    from .client import Skewtape

POLYMARKET_CLOB_URL = "https://clob.polymarket.com"
KALSHI_FRACTION_MICRO = 10_000
"""Kalshi's smallest count where a market allows fractions: 0.01 contracts."""


class BookUnavailable(Exception):
    """A book reader could not read the book; str(err) is the reason the
    quote names (venue_unreachable)."""


@dataclass(frozen=True)
class BookRequest:
    """What a book reader is asked for: the member's venue and market, the
    token of the outcome the quote takes, and the side (buy reads the asks,
    sell the bids)."""

    venue: str
    market_id: str
    token_id: str
    side: str


BookReader = Callable[[BookRequest, httpx.Client], Book]


def micros(value: Any, *, up: bool = False) -> int:
    """A decimal amount (a string, int, float or Decimal) in millionths, exact
    when it has at most six decimals, otherwise rounded up or down."""
    try:
        d = Decimal(str(value)) * MICRO
    except InvalidOperation as exc:
        raise ValueError(f"not a number: {value!r}") from exc
    if not d.is_finite():
        raise ValueError(f"not a finite number: {value!r}")
    return int(d.to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR))


def read_polymarket_book(req: BookRequest, http: httpx.Client) -> Book:
    """The token's book from Polymarket's CLOB (GET /book?token_id=), the asks
    for a buy and the bids for a sell: levels as {"price", "size"} decimal
    strings, in dollars and contracts, as the CLOB's market channel sends
    them, and min_order_size in contracts. An ask's price rounds up and a
    bid's down past six decimals, and sizes down, so a quote never counts on
    more than the book holds.

    TODO(decision): the shape is the CLOB's book as the market channel's
    book event carries it (internal/venue/polymarket/live.go); the REST page
    could not be read on 14 Nov 2026 (docs.polymarket.com served an expired
    certificate). A staging recording of one /book reply confirms it, and
    shows whether the CLOB answers 404 for a token with no book (a closed
    market), which would then read as an empty book, not unreachable."""
    try:
        resp = http.get(f"{POLYMARKET_CLOB_URL}/book", params={"token_id": req.token_id})
    except httpx.HTTPError as exc:
        raise BookUnavailable(f"{type(exc).__name__}: {exc}") from exc
    if resp.status_code != 200:
        raise BookUnavailable(f"clob.polymarket.com answered HTTP {resp.status_code}")
    try:
        body = resp.json()
        raw = body.get("asks" if req.side == SIDE_BUY else "bids") or []
        levels = []
        for lv in raw:
            size = micros(lv["size"])
            if size > 0:
                levels.append(Level(micros(lv["price"], up=req.side == SIDE_BUY), size))
        min_size = micros(body["min_order_size"], up=True) if body.get("min_order_size") not in (None, "") else 0
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise BookUnavailable(f"clob.polymarket.com sent a book this version cannot read ({exc})") from exc
    return Book(levels, min_size_micro=min_size)


def read_kalshi_book(req: BookRequest, http: httpx.Client) -> Book:
    """A kalshi member's book from Kalshi's public orderbook
    (GET /markets/{ticker}/orderbook, through skewtape.kalshi with no key, one
    try). Kalshi lists bids only, yes and no: a no bid at p is a yes ask at
    1 - p. So a buy of yes takes the no bids at 1 - p (rounded up past six
    decimals) and a buy of no the yes bids at 1 - p; a sell of yes takes the
    yes bids and a sell of no the no bids (rounded down). Counts are rounded
    down to millionths.

    The size step: Kalshi counts in hundredths of a contract where a market
    allows fractions and in whole contracts elsewhere (docs.kalshi.com,
    fixed-point migration, 5 Nov 2026), and names no field that says which.
    A book with a fractional count on either side is taken as fractional
    (0.01); any other as whole contracts, so a quote never counts on a size
    the market may refuse. Kalshi documents no minimum order beyond that."""
    if req.token_id not in ("yes", "no"):
        raise BookUnavailable(f"Kalshi's book has a yes and a no side, and the token is {req.token_id!r}")
    try:
        book = Kalshi(httpx_client=http, max_retries=0).orderbook(req.market_id)
    except KalshiError as exc:
        raise BookUnavailable(f"Kalshi's orderbook for {req.market_id}: {exc}") from exc
    except httpx.HTTPError as exc:
        raise BookUnavailable(f"{type(exc).__name__}: {exc}") from exc
    # skewtape.kalshi leaves out a row that is not [price, count]: here that
    # is a book this version cannot read, not a thinner side, which would
    # quietly move a quote to another venue.
    sides = book.raw.get("orderbook_fp") if isinstance(book.raw, dict) else None
    for side, parsed in (("yes_dollars", book.yes), ("no_dollars", book.no)):
        rows = sides.get(side) if isinstance(sides, dict) else None
        if rows is not None and (not isinstance(rows, list) or len(rows) != len(parsed)):
            raise BookUnavailable(f"Kalshi sent a book this version cannot read (a row of {side} is not [price, count])")
    same, other = (book.yes, book.no) if req.token_id == "yes" else (book.no, book.yes)
    buy = req.side == SIDE_BUY
    try:
        levels = []
        for lv in other if buy else same:
            size = micros(lv.count_fp)
            price = Decimal(lv.price_dollars)
            if not Decimal(0) < price < Decimal(1):
                raise ValueError(f"price {lv.price_dollars} is outside (0, 1)")
            if size > 0:
                levels.append(Level(micros(Decimal(1) - price, up=True) if buy else micros(price), size))
        fractional = any(micros(lv.count_fp) % MICRO != 0 for lv in [*book.yes, *book.no])
    except (ValueError, ArithmeticError) as exc:
        raise BookUnavailable(f"Kalshi sent a book this version cannot read ({exc})") from exc
    return Book(levels, size_step_micro=KALSHI_FRACTION_MICRO if fractional else MICRO)


def read_kalshi_book_through_dflow(req: BookRequest, http: httpx.Client) -> Book:
    """A kalshi_dflow member trades through DFlow (ADR-0016), whose orderbook
    needs DFlow access, not set up yet, so the member is left out with that
    reason, plainly; nothing reads the book another way. (A kalshi member is
    read from Kalshi's own book: read_kalshi_book.)

    TODO(decision): DFlow's orderbook endpoint, its shape and the key it
    needs (production access is by request). Until then a caller can pass its
    own reader in book_readers."""
    raise BookUnavailable("kalshi_dflow's book is read through DFlow's orderbook, and DFlow access is not set up yet")


DEFAULT_BOOK_READERS: Mapping[str, BookReader] = {
    "polymarket": read_polymarket_book,
    "kalshi": read_kalshi_book,
    "kalshi_dflow": read_kalshi_book_through_dflow,
}


def _names(member: QuoteContextMember) -> dict[str, str]:
    """Each outcome's name (its label, or its token id when the market gives
    two outcomes the same label) to its token id."""
    labels = [o.label for o in member.tokens]
    repeats = len(set(labels)) != len(labels)
    return {(o.token_id if repeats else o.label): o.token_id for o in member.tokens}


def _token_for(member: QuoteContextMember, outcome: str) -> str | None:
    names = _names(member)
    for name, event_outcome in member.outcome_map.to_dict().items():
        if event_outcome == outcome and name in names:
            return names[name]
    return None


def _fee(member: QuoteContextMember) -> FeeSchedule | None:
    fee = member.fee
    if fee is None:
        return None
    taker = {k: int(v) for k, v in fee.taker_params.to_dict().items()}
    min_fee = fee.min_fee_micros
    return FeeSchedule(str(fee.formula), str(fee.rounding), taker, None if min_fee is None or not isinstance(min_fee, int) else min_fee)


def outcomes_of(context: QuoteContext) -> list[str]:
    """The event's outcome names a quote can take, as the members' outcome
    maps name them."""
    seen: list[str] = []
    for m in context.members:
        for v in m.outcome_map.to_dict().values():
            if v not in seen:
                seen.append(v)
    return seen


def quote_from_context(
    context: QuoteContext,
    *,
    outcome: str,
    side: str,
    size: Any,
    allow_rule_mismatch: bool = False,
    book_readers: Mapping[str, BookReader] | None = None,
    http: httpx.Client,
) -> QuoteResult:
    """A quote on a context already read: each member's book read with its
    venue's reader (book_readers first, then the defaults), then
    quote_math.compute_quote. A member whose fee_status is blocked is left
    out without reading anything."""
    if side not in (SIDE_BUY, SIDE_SELL):
        raise InvalidQuoteInputError(f"side {side!r} is neither buy nor sell")
    try:
        size_micro = micros(size)
    except ValueError as exc:
        raise InvalidQuoteInputError(str(exc)) from exc
    if micros(size, up=True) != size_micro:
        raise InvalidQuoteInputError(f"size {size} has more than six decimals")
    known = outcomes_of(context)
    if outcome not in known:
        raise InvalidQuoteInputError(f"outcome {outcome!r} is not one of the event's: {', '.join(known) or 'none'}")
    if not context.resolution_equal and not allow_rule_mismatch:
        # Before any book is read (ARCHITECTURE 13.1, step 2).
        raise RuleMismatchError(context.rule_note)
    readers = {**DEFAULT_BOOK_READERS, **(book_readers or {})}
    members: list[Member] = []
    for m in context.members:
        status = str(m.fee_status)
        member = Member(
            venue=m.venue,
            market_id=m.market_id,
            token_id="",
            fee_status=status,
            fee_per=str(m.fee_per),
            fee=_fee(m),
            blocked=status == FEE_BLOCKED,
        )
        if member.blocked:
            members.append(member)
            continue
        token = _token_for(m, outcome)
        if token is None:
            member.unreachable = f"no token of the market maps to {outcome!r}"
            members.append(member)
            continue
        member.token_id = token
        reader = readers.get(m.venue)
        if reader is None:
            member.unreachable = f"sk.quote has no book reader for {m.venue}; pass one in book_readers"
            members.append(member)
            continue
        try:
            member.book = reader(BookRequest(m.venue, m.market_id, token, side), http)
        except BookUnavailable as exc:
            member.unreachable = str(exc) or "the book could not be read"
        members.append(member)
    return compute_quote(
        QuoteInput(
            event_id=context.event_id,
            side=side,
            size_micro=size_micro,
            resolution_equal=context.resolution_equal,
            rule_note=context.rule_note,
            members=members,
            allow_rule_mismatch=allow_rule_mismatch,
        )
    )


class Quote:
    """sk.quote(event_id, outcome="yes", side="buy", size=100) returns a
    quote_math.QuoteResult in micro-units: the best plan (one venue or a
    split) with its legs, every reachable venue alone, the members left out
    and why, and warnings (rule_mismatch, fee_unknown, partial). size is in
    contracts (up to six decimals). A rule mismatch raises RuleMismatchError
    unless allow_rule_mismatch=True; no readable book raises
    VenueUnreachableError. sk.quote.context(event_id) is the context alone.

    Books are read with venue_client, a plain httpx.Client that never
    carries the Skewtape key (built on first use; set it to use your own)."""

    def __init__(self, sk: Skewtape):
        self._sk = sk
        self.venue_client: httpx.Client | None = None

    def context(self, event_id: str) -> QuoteContext:
        return self._sk._call(get_quote_context, event_id)

    def __call__(
        self,
        event_id: str,
        *,
        outcome: str,
        side: str,
        size: Any,
        allow_rule_mismatch: bool = False,
        book_readers: Mapping[str, BookReader] | None = None,
    ) -> QuoteResult:
        if self.venue_client is None:
            self.venue_client = httpx.Client(timeout=10.0, headers={"User-Agent": f"skewtape-python/{__version__}"})
        return quote_from_context(
            self.context(event_id),
            outcome=outcome,
            side=side,
            size=size,
            allow_rule_mismatch=allow_rule_mismatch,
            book_readers=book_readers,
            http=self.venue_client,
        )

    def close(self) -> None:
        if self.venue_client is not None:
            self.venue_client.close()
