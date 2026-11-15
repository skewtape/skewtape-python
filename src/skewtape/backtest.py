"""Fee-aware P&L for a list of trades the caller supplies, over the history
Skewtape records (story E4).

This is arithmetic on history. Each trade is priced at its own price, or at
the last recorded fill or candle at or before its time; the fee the schedule
in force charges is taken off; every position is then valued at the outcome
its market resolved to, or, still open, at the last recorded price at or
before as_of. Nothing is read from after as_of. It forecasts nothing, suggests
no trade and optimises nothing: the result is what these trades come to on the
record, before and after fees.

Amounts are exact integers in raw units (a position's at its fill decimals,
totals at the largest decimals among the positions); prices are exact
fractions, shown as decimal strings when they end. conformance/backtest.json
pins the arithmetic, and the Python and TypeScript SDKs pass the same vectors.

    from skewtape.backtest import run_backtest

    result = run_backtest(trades, fees=fees, markets=markets, resolutions=resolutions, fills=fills, as_of=as_of)
    print(result.totals.pnl, result.totals.fees)

sk.backtest(trades) fetches the fees, markets, resolutions and price history
for the trades first, then runs the same function.
"""

from __future__ import annotations

import bisect
import datetime as dt
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from typing import Any

from .errors import SkewtapeError
from .fees import COLLATERAL_MICROS_DECIMALS, FeeRow, maker_fee_raw, select_fee_row, taker_fee_raw

CANDLE_SECONDS = {"1m": 60, "1h": 3600, "1d": 86400}


class BacktestError(SkewtapeError):
    """A backtest that cannot run as asked; .code says why: bad_trade,
    after_as_of, price_missing, fee_row_missing, decimals_mismatch."""


# ---- plain values -----------------------------------------------------------


def _plain(value: Any) -> Any:
    if hasattr(value, "to_dict"):
        return value.to_dict()
    return getattr(value, "value", value)


def _get(row: Any, key: str, default: Any = None) -> Any:
    if isinstance(row, Mapping):
        value = row.get(key, default)
    else:
        value = getattr(row, key, default)
    value = _plain(value)
    if value.__class__.__name__ == "Unset":
        return default
    return value


def _time(value: Any, what: str) -> dt.datetime:
    value = _plain(value)
    if isinstance(value, dt.datetime):
        return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)
    if isinstance(value, str) and value:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)
    raise BacktestError(f"{what}: {value!r} is not a time", code="bad_trade")


def _opt_time(value: Any) -> dt.datetime | None:
    value = _plain(value)
    if value is None or value == "" or value.__class__.__name__ == "Unset":
        return None
    return _time(value, "time")


def _fraction(value: Any, what: str) -> Fraction:
    """An exact fraction from a decimal string, an int, a Decimal or a float
    (read as its shortest decimal form, as JavaScript reads it)."""
    if isinstance(value, bool):
        raise BacktestError(f"{what}: {value!r} is not a number", code="bad_trade")
    if isinstance(value, Fraction):
        return value
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, Decimal):
        return Fraction(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise BacktestError(f"{what}: {value!r} is not finite", code="bad_trade")
        return Fraction(repr(value))
    if isinstance(value, str):
        try:
            return Fraction(value.strip())
        except (ValueError, ZeroDivisionError) as exc:
            raise BacktestError(f"{what}: {value!r} is not a number", code="bad_trade") from exc
    raise BacktestError(f"{what}: {value!r} is not a number", code="bad_trade")


def round_half_up(x: Fraction) -> int:
    """floor(x + 1/2): a half rounds toward the larger integer."""
    return math.floor(x + Fraction(1, 2))


def fraction_str(x: Fraction) -> str:
    """An exact fraction as a decimal string when it ends ("0.58", "-3",
    "0.0480"-style trailing zeros dropped), else as "n/d"."""
    den = x.denominator
    twos = fives = 0
    while den % 2 == 0:
        den //= 2
        twos += 1
    while den % 5 == 0:
        den //= 5
        fives += 1
    if den != 1:
        return f"{x.numerator}/{x.denominator}"
    places = max(twos, fives)
    scaled = abs(x.numerator) * (10**places // x.denominator)
    sign = "-" if x < 0 else ""
    if places == 0:
        return f"{sign}{scaled}"
    digits = str(scaled).rjust(places + 1, "0")
    whole, frac = digits[:-places], digits[-places:].rstrip("0")
    return f"{sign}{whole}.{frac}" if frac else f"{sign}{whole}"


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")


# ---- inputs ---------------------------------------------------------------------


@dataclass(frozen=True)
class Trade:
    """One trade to replay. side is buy or sell (of token_id), role taker
    (the default) or maker. The size is size (shares, a decimal) or size_raw
    (raw units at decimals); the price is price (0 to 1), or notional_raw (raw
    units, exact), or neither, and then the history prices it. decimals and
    fee_category default to the history's and the market's."""

    venue: str
    market_id: str
    token_id: str
    side: str
    ts: dt.datetime | str
    size: Any = None
    size_raw: int | None = None
    price: Any = None
    notional_raw: int | None = None
    role: str = "taker"
    decimals: int | None = None
    fee_category: str | None = None

    @classmethod
    def of(cls, value: Any) -> Trade:
        if isinstance(value, Trade):
            return value
        if not isinstance(value, Mapping):
            raise BacktestError(f"{value!r} is not a trade (a Trade or a mapping)", code="bad_trade")
        known = set(cls.__dataclass_fields__)
        unknown = set(value) - known
        if unknown:
            raise BacktestError(f"a trade has unknown fields {sorted(unknown)}", code="bad_trade")
        missing = [k for k in ("venue", "market_id", "token_id", "side", "ts") if value.get(k) in (None, "")]
        if missing:
            raise BacktestError(f"a trade needs {missing}", code="bad_trade")
        return cls(**{k: value[k] for k in value})


Key = tuple[str, str, str]


@dataclass
class _Price:
    at: dt.datetime
    price: Fraction
    decimals: int | None
    source: str


def _history(fills: Iterable[Any], candles: Iterable[Any]) -> tuple[dict[Key, list[_Price]], dict[Key, list[_Price]]]:
    by_fill: dict[Key, list[_Price]] = {}
    for f in fills:
        if _get(f, "blocked") is True:
            continue
        size_raw, notional_raw = _get(f, "size_raw"), _get(f, "notional_raw")
        if not isinstance(size_raw, int) or not isinstance(notional_raw, int) or size_raw <= 0:
            continue
        key = (str(_get(f, "venue")), str(_get(f, "market_id")), str(_get(f, "token_id")))
        by_fill.setdefault(key, []).append(
            _Price(_time(_get(f, "ts"), "fill ts"), Fraction(notional_raw, size_raw), _get(f, "decimals"), "fill")
        )
    by_candle: dict[Key, list[_Price]] = {}
    for c in candles:
        res = str(_get(c, "res"))
        if res not in CANDLE_SECONDS or _get(c, "close") is None:
            continue
        key = (str(_get(c, "venue")), str(_get(c, "market_id")), str(_get(c, "token_id")))
        end = _time(_get(c, "ts"), "candle ts") + dt.timedelta(seconds=CANDLE_SECONDS[res])
        by_candle.setdefault(key, []).append(_Price(end, _fraction(_get(c, "close"), "candle close"), _get(c, "decimals"), "candle"))
    for table in (by_fill, by_candle):
        for rows in table.values():
            rows.sort(key=lambda p: p.at)  # stable: equal times keep input order, the last one is used
    return by_fill, by_candle


def _last_at_or_before(rows: list[_Price] | None, t: dt.datetime) -> _Price | None:
    if not rows:
        return None
    i = bisect.bisect_right([p.at for p in rows], t)
    return rows[i - 1] if i else None


# ---- results --------------------------------------------------------------------


@dataclass(frozen=True)
class TradeResult:
    """One trade as replayed: the size, notional and fee in raw units at
    decimals, the price and where it came from (given, notional, fill or
    candle), the fee row used and the cash it moved (negative for a buy)."""

    index: int
    venue: str
    market_id: str
    token_id: str
    side: str
    role: str
    ts: dt.datetime
    decimals: int
    size_raw: int
    notional_raw: int
    price: Fraction
    price_source: str
    fee_raw: int
    fee_category: str | None
    fee_row_effective_from: dt.datetime | None
    cash_raw: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "venue": self.venue,
            "market_id": self.market_id,
            "token_id": self.token_id,
            "side": self.side,
            "role": self.role,
            "ts": _iso(self.ts),
            "decimals": self.decimals,
            "size_raw": self.size_raw,
            "notional_raw": self.notional_raw,
            "price": fraction_str(self.price),
            "price_source": self.price_source,
            "fee_raw": self.fee_raw,
            "fee_category": self.fee_category,
            "fee_row_effective_from": None if self.fee_row_effective_from is None else _iso(self.fee_row_effective_from),
            "cash_raw": self.cash_raw,
        }


@dataclass(frozen=True)
class PositionResult:
    """One (venue, market, token) position after every trade: the shares held,
    what was paid and received, the fees, and its value at as_of: the
    resolution's payout (status resolved, or voided with a void_payout), or
    the last price on record (status open, value_source mark). value_raw and
    pnl_raw are None when nothing values it."""

    venue: str
    market_id: str
    token_id: str
    decimals: int
    shares_raw: int
    bought_raw: int
    sold_raw: int
    fees_raw: int
    cash_raw: int
    status: str
    outcome: str | None
    payout: Fraction | None
    mark_price: Fraction | None
    value_raw: int | None
    value_source: str | None
    pnl_raw: int | None
    pnl_before_fees_raw: int | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "venue": self.venue,
            "market_id": self.market_id,
            "token_id": self.token_id,
            "decimals": self.decimals,
            "shares_raw": self.shares_raw,
            "bought_raw": self.bought_raw,
            "sold_raw": self.sold_raw,
            "fees_raw": self.fees_raw,
            "cash_raw": self.cash_raw,
            "status": self.status,
            "outcome": self.outcome,
            "payout": None if self.payout is None else fraction_str(self.payout),
            "mark_price": None if self.mark_price is None else fraction_str(self.mark_price),
            "value_raw": self.value_raw,
            "value_source": self.value_source,
            "pnl_raw": self.pnl_raw,
            "pnl_before_fees_raw": self.pnl_before_fees_raw,
        }


@dataclass(frozen=True)
class Totals:
    """Every position summed at decimals (the largest among them): P&L after
    and before fees, the fees of those positions (the fee impact:
    pnl_before_fees_raw minus pnl_raw), realized (settled by a resolution)
    and unrealized (marked) P&L. complete is False when some position has no
    value; its P&L is then left out of the sums and named in the warnings,
    and fees_paid_raw, every trade's fee, is more than fees_raw."""

    decimals: int
    pnl_raw: int
    pnl_before_fees_raw: int
    fees_raw: int
    fees_paid_raw: int
    realized_pnl_raw: int
    unrealized_pnl_raw: int
    complete: bool

    @property
    def pnl(self) -> Decimal:
        return Decimal(self.pnl_raw).scaleb(-self.decimals)

    @property
    def pnl_before_fees(self) -> Decimal:
        return Decimal(self.pnl_before_fees_raw).scaleb(-self.decimals)

    @property
    def fees(self) -> Decimal:
        return Decimal(self.fees_raw).scaleb(-self.decimals)

    def to_dict(self) -> dict[str, Any]:
        return {
            "decimals": self.decimals,
            "pnl_raw": self.pnl_raw,
            "pnl_before_fees_raw": self.pnl_before_fees_raw,
            "fees_raw": self.fees_raw,
            "fees_paid_raw": self.fees_paid_raw,
            "realized_pnl_raw": self.realized_pnl_raw,
            "unrealized_pnl_raw": self.unrealized_pnl_raw,
            "complete": self.complete,
        }


@dataclass(frozen=True)
class BacktestWarning:
    """Something the caller should know: code (fee_row_missing, oversold,
    trade_after_resolution, outcome_unmatched, voided_unsettled, no_mark),
    a sentence, and the trade index or the position it is about."""

    code: str
    message: str
    trade: int | None = None
    position: Key | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "trade": self.trade, "position": None if self.position is None else list(self.position)}


@dataclass(frozen=True)
class BacktestResult:
    as_of: dt.datetime
    trades: list[TradeResult]
    positions: list[PositionResult]
    totals: Totals
    warnings: list[BacktestWarning] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": _iso(self.as_of),
            "trades": [t.to_dict() for t in self.trades],
            "positions": [p.to_dict() for p in self.positions],
            "totals": self.totals.to_dict(),
            "warnings": [w.to_dict() for w in self.warnings],
        }


# ---- the run --------------------------------------------------------------------


@dataclass
class _Position:
    decimals: int
    shares_raw: int = 0
    bought_raw: int = 0
    sold_raw: int = 0
    fees_raw: int = 0
    cash_raw: int = 0


def _resolution_state(rows: list[Any], as_of: dt.datetime) -> Any | None:
    """The market's resolution event in force at as_of: the highest seq whose
    time (resolved_at, else created_at) is at or before as_of."""
    best = None
    best_seq = None
    for r in rows:
        t = _opt_time(_get(r, "resolved_at")) or _opt_time(_get(r, "created_at"))
        if t is None or t > as_of:
            continue
        seq = int(_get(r, "seq", 0))
        if best is None or seq > best_seq:
            best, best_seq = r, seq
    return best


def settled_at(rows: Iterable[Any], as_of: Any) -> bool:
    """Whether a market's resolution events settle its positions at as_of,
    so they need no mark: resolved to an outcome, or voided (valued by
    void_payout, or left unvalued with a warning). sk.backtest reads the
    as_of window only for markets this is false for."""
    state = _resolution_state(list(rows), _time(as_of, "as_of"))
    event = None if state is None else _get(state, "event_type")
    return (event == "resolved" and _get(state, "outcome") is not None) or event == "voided"


def _event_time(row: Any) -> dt.datetime | None:
    return _opt_time(_get(row, "resolved_at")) or _opt_time(_get(row, "created_at"))


def _token_for_outcome(outcome: str, market: Any | None, token_id: str) -> str | None:
    """The token an outcome names: a token_id of the market (Kalshi's yes or
    no), else the one outcome whose label it is (Polymarket's 1 or 2). With
    no market only an outcome equal to the position's own token is known;
    any other could be a label, so it stays unmatched."""
    if market is None:
        return outcome if outcome == token_id else None
    outcomes = _get(market, "outcomes") or []
    tokens = [str(_get(o, "token_id")) for o in outcomes]
    if outcome in tokens:
        return outcome
    labelled = [str(_get(o, "token_id")) for o in outcomes if str(_get(o, "label")) == outcome]
    return labelled[0] if len(labelled) == 1 else None


def run_backtest(
    trades: Iterable[Any],
    *,
    as_of: dt.datetime | str,
    fees: Iterable[Any],
    markets: Iterable[Any] = (),
    resolutions: Iterable[Any] = (),
    fills: Iterable[Any] = (),
    candles: Iterable[Any] = (),
    prefer: str = "fills",
    void_payout: Any = None,
    on_missing_fee: str = "error",
) -> BacktestResult:
    """Replay trades over the history given and value every position at
    as_of. prefer chooses between fills and candles when both price a time
    (each is used alone when only it has a price there). void_payout, a
    decimal per share, settles a voided market; without it a voided position
    stays unvalued, since what a venue pays on a void is its rule, not ours.
    on_missing_fee error (the default) refuses a trade no fee row covers;
    zero counts its fee as zero and says so in the warnings."""
    as_of_t = _time(as_of, "as_of")
    if prefer not in ("fills", "candles"):
        raise BacktestError(f"prefer is fills or candles, not {prefer!r}", code="bad_trade")
    if on_missing_fee not in ("error", "zero"):
        raise BacktestError(f"on_missing_fee is error or zero, not {on_missing_fee!r}", code="bad_trade")
    void = None if void_payout is None else _fraction(void_payout, "void_payout")
    if void is not None and not 0 <= void <= 1:
        raise BacktestError("void_payout is between 0 and 1", code="bad_trade")

    fee_rows = [FeeRow.of(r) for r in fees]
    market_by: dict[tuple[str, str], Any] = {(str(_get(m, "venue")), str(_get(m, "market_id"))): m for m in markets}
    res_by: dict[tuple[str, str], list[Any]] = {}
    for r in resolutions:
        res_by.setdefault((str(_get(r, "venue")), str(_get(r, "market_id"))), []).append(r)
    by_fill, by_candle = _history(fills, candles)

    def history_price(key: Key, t: dt.datetime) -> _Price | None:
        first, second = (by_fill, by_candle) if prefer == "fills" else (by_candle, by_fill)
        return _last_at_or_before(first.get(key), t) or _last_at_or_before(second.get(key), t)

    def any_decimals(key: Key) -> int | None:
        for table in (by_fill, by_candle):
            for p in table.get(key, []):
                if p.decimals is not None:
                    return int(p.decimals)
        return None

    parsed = [(i, Trade.of(t)) for i, t in enumerate(trades)]
    for i, t in parsed:
        if t.side not in ("buy", "sell"):
            raise BacktestError(f"trade {i}: side is buy or sell, not {t.side!r}", code="bad_trade")
        if t.role not in ("taker", "maker"):
            raise BacktestError(f"trade {i}: role is taker or maker, not {t.role!r}", code="bad_trade")
        if (t.size is None) == (t.size_raw is None):
            raise BacktestError(f"trade {i}: give size or size_raw, one of them", code="bad_trade")
        if t.price is not None and t.notional_raw is not None:
            raise BacktestError(f"trade {i}: give price or notional_raw, not both", code="bad_trade")
    timed = sorted(((_time(t.ts, f"trade {i} ts"), i, t) for i, t in parsed), key=lambda x: (x[0], x[1]))

    warnings: list[BacktestWarning] = []
    missing_fee: list[int] = []
    withheld: list[int] = []
    results: list[TradeResult] = []
    positions: dict[Key, _Position] = {}
    for ts, i, t in timed:
        if ts > as_of_t:
            raise BacktestError(f"trade {i} at {_iso(ts)} is after as_of {_iso(as_of_t)}", code="after_as_of")
        key: Key = (t.venue, t.market_id, t.token_id)
        hist = None
        if t.price is None and t.notional_raw is None:
            hist = history_price(key, ts)
            if hist is None:
                raise BacktestError(
                    f"trade {i}: no price given and no fill or candle of {t.venue} {t.market_id} {t.token_id} at or before {_iso(ts)}",
                    code="price_missing",
                )
        decimals = t.decimals if t.decimals is not None else (hist.decimals if hist and hist.decimals is not None else any_decimals(key))
        if decimals is None:
            decimals = COLLATERAL_MICROS_DECIMALS
        decimals = int(decimals)
        if t.size_raw is not None:
            size_raw = int(t.size_raw)
        else:
            shares = _fraction(t.size, f"trade {i} size") * 10**decimals
            if shares.denominator != 1:
                raise BacktestError(f"trade {i}: size {t.size} has more places than {decimals} decimals hold", code="bad_trade")
            size_raw = shares.numerator
        if size_raw <= 0:
            raise BacktestError(f"trade {i}: the size must be positive", code="bad_trade")
        if t.notional_raw is not None:
            notional_raw = int(t.notional_raw)
            price, source = Fraction(notional_raw, size_raw), "notional"
        else:
            price = _fraction(t.price, f"trade {i} price") if t.price is not None else hist.price  # type: ignore[union-attr]
            source = "given" if t.price is not None else hist.source  # type: ignore[union-attr]
            notional_raw = round_half_up(price * size_raw)
        if not 0 <= notional_raw <= size_raw or not 0 <= price <= 1:
            raise BacktestError(f"trade {i}: the price must be between 0 and 1", code="bad_trade")

        market = market_by.get((t.venue, t.market_id))
        category = t.fee_category if t.fee_category is not None else (_get(market, "fee_category") if market is not None else None)
        row = select_fee_row(fee_rows, t.venue, category, ts)
        if row is None:
            if on_missing_fee == "error":
                missing_fee.append(i)
                if category is None and market is not None and _get(market, "blocked") is True:
                    withheld.append(i)
                continue
            fee = 0
            warnings.append(BacktestWarning("fee_row_missing", f"no fee row covers {t.venue} category {category} at {_iso(ts)}: its fee is counted as zero", trade=i))
        else:
            fee = (taker_fee_raw if t.role == "taker" else maker_fee_raw)(row, size_raw, notional_raw, decimals)

        pos = positions.setdefault(key, _Position(decimals=decimals))
        if pos.decimals != decimals:
            raise BacktestError(f"trade {i}: {decimals} decimals, where this position's other trades have {pos.decimals}", code="decimals_mismatch")
        if t.side == "buy":
            cash = -notional_raw - fee
            pos.shares_raw += size_raw
            pos.bought_raw += notional_raw
        else:
            cash = notional_raw - fee
            pos.shares_raw -= size_raw
            pos.sold_raw += notional_raw
            if pos.shares_raw < 0:
                warnings.append(BacktestWarning("oversold", f"trade {i} sells more {t.token_id} than the trades before it bought", trade=i))
        pos.fees_raw += fee
        pos.cash_raw += cash
        state = _resolution_state(res_by.get((t.venue, t.market_id), []), ts)
        if state is not None and _get(state, "event_type") in ("resolved", "voided"):
            warnings.append(BacktestWarning("trade_after_resolution", f"trade {i} is after its market's {_get(state, 'event_type')} event", trade=i))
        results.append(
            TradeResult(
                index=i,
                venue=t.venue,
                market_id=t.market_id,
                token_id=t.token_id,
                side=t.side,
                role=t.role,
                ts=ts,
                decimals=decimals,
                size_raw=size_raw,
                notional_raw=notional_raw,
                price=price,
                price_source=source,
                fee_raw=fee,
                fee_category=None if row is None else row.category,
                fee_row_effective_from=None if row is None else row.effective_from,
                cash_raw=cash,
            )
        )
    if missing_fee:
        why = f" (the data policy withholds the fee_category of the markets of trades {withheld})" if withheld else ""
        raise BacktestError(
            f"no fee row covers trades {missing_fee}{why}: pass fee_category on the trade, the fee rows that apply, or on_missing_fee='zero'",
            code="fee_row_missing",
        )

    out_positions: list[PositionResult] = []
    for key, pos in positions.items():
        venue, market_id, token_id = key
        market = market_by.get((venue, market_id))
        state = _resolution_state(res_by.get((venue, market_id), []), as_of_t)
        event = None if state is None else _get(state, "event_type")
        status, outcome, payout, mark, value_source = "open", None, None, None, None
        value_raw: int | None = None
        if event == "resolved" and _get(state, "outcome") is not None:
            outcome = str(_get(state, "outcome"))
            token = _token_for_outcome(outcome, market, token_id)
            if token is None:
                # Resolved, but to an outcome this position cannot be placed
                # against: no payout, and no mark either (the market is over).
                status = "resolved"
                warnings.append(BacktestWarning("outcome_unmatched", f"{venue} {market_id} resolved to {outcome}, which no outcome of the market names: pass the market", position=key))
            else:
                status, payout, value_source = "resolved", Fraction(1 if token == token_id else 0), "resolution"
        elif event == "voided":
            if void is None:
                status = "voided"
                warnings.append(BacktestWarning("voided_unsettled", f"{venue} {market_id} was voided: pass void_payout to value it", position=key))
            else:
                status, payout, value_source = "voided", void, "void_payout"
        if payout is not None:
            value_raw = round_half_up(payout * pos.shares_raw)
        elif status == "open":
            hist = history_price(key, as_of_t)
            if hist is None:
                warnings.append(BacktestWarning("no_mark", f"no fill or candle of {venue} {market_id} {token_id} at or before as_of values this open position", position=key))
            else:
                mark, value_source = hist.price, "mark"
                value_raw = round_half_up(mark * pos.shares_raw)
        pnl = None if value_raw is None else pos.cash_raw + value_raw
        out_positions.append(
            PositionResult(
                venue=venue,
                market_id=market_id,
                token_id=token_id,
                decimals=pos.decimals,
                shares_raw=pos.shares_raw,
                bought_raw=pos.bought_raw,
                sold_raw=pos.sold_raw,
                fees_raw=pos.fees_raw,
                cash_raw=pos.cash_raw,
                status=status,
                outcome=outcome,
                payout=payout,
                mark_price=mark,
                value_raw=value_raw,
                value_source=value_source,
                pnl_raw=pnl,
                pnl_before_fees_raw=None if pnl is None else pnl + pos.fees_raw,
            )
        )

    top = max((p.decimals for p in out_positions), default=COLLATERAL_MICROS_DECIMALS)

    def scaled(p: PositionResult, v: int) -> int:
        return v * 10 ** (top - p.decimals)

    valued = [p for p in out_positions if p.pnl_raw is not None]
    totals = Totals(
        decimals=top,
        pnl_raw=sum(scaled(p, p.pnl_raw) for p in valued),  # type: ignore[arg-type]
        pnl_before_fees_raw=sum(scaled(p, p.pnl_before_fees_raw) for p in valued),  # type: ignore[arg-type]
        fees_raw=sum(scaled(p, p.fees_raw) for p in valued),
        fees_paid_raw=sum(scaled(p, p.fees_raw) for p in out_positions),
        realized_pnl_raw=sum(scaled(p, p.pnl_raw) for p in valued if p.value_source != "mark"),  # type: ignore[arg-type]
        unrealized_pnl_raw=sum(scaled(p, p.pnl_raw) for p in valued if p.value_source == "mark"),  # type: ignore[arg-type]
        complete=len(valued) == len(out_positions),
    )
    results.sort(key=lambda r: r.index)
    return BacktestResult(as_of=as_of_t, trades=results, positions=out_positions, totals=totals, warnings=warnings)


__all__ = [
    "BacktestError",
    "BacktestResult",
    "PositionResult",
    "Totals",
    "Trade",
    "TradeResult",
    "BacktestWarning",
    "fraction_str",
    "round_half_up",
    "run_backtest",
]
