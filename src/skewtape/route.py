"""sk.route: an unsigned order for the developer to sign and submit (F2,
ADR-0016, ARCHITECTURE 13.3).

route() builds and checks an order, and stops there: it never signs, never
sends, never takes a private key, and needs no Skewtape key. Every code and
fee it carries is the developer's own: the Polymarket builder code, the DFlow
fee account and fee. Omitting them sends none, and no Skewtape value exists
in this package (a test scans it). The developer is responsible for their
users: who may trade where, and under which terms (sk.geoblock helps with
Polymarket's).

    order = skewtape.route(
        venue="polymarket", exchange="ctf", token_id="7132...", side="BUY",
        price="0.52", size="10", tick_size="0.01", maker="0xYourAddress",
        builder="0xYourBuilderCode",  # optional, yours
    )
    signature = your_wallet.sign_typed_data(order.typed_data)
    body = order.post_body(signature=signature, owner=your_clob_api_key)
"""

from __future__ import annotations

import re
import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, ROUND_UP, Context, Decimal, DivisionByZero, InvalidOperation, Overflow, localcontext
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from .errors import SkewtapeError

if TYPE_CHECKING:
    from .route_hyperliquid import HyperliquidOrder


class RouteError(SkewtapeError, ValueError):
    """An order route() refuses to build: a value missing, malformed or out
    of the venue's range. Nothing was signed or sent."""


# --- Polymarket --------------------------------------------------------------

# The V2 order the exchange hashes (Polymarket/ctf-exchange-v2 @ 5c65f2d,
# src/exchange/libraries/Structs.sol:
# "Order(uint256 salt,address maker,address signer,uint256 tokenId,uint256
# makerAmount,uint256 takerAmount,uint8 side,uint8 signatureType,uint256
# timestamp,bytes32 metadata,bytes32 builder)", ORDER_TYPEHASH
# 0xbb86318a...818589), the same type docs.polymarket.com/trading/place-orders.md
# gives. `signature` is not hashed, and `expiration` is not part of the order:
# it rides in the POST body only.
POLYMARKET_ORDER_TYPE = [
    {"name": "salt", "type": "uint256"},
    {"name": "maker", "type": "address"},
    {"name": "signer", "type": "address"},
    {"name": "tokenId", "type": "uint256"},
    {"name": "makerAmount", "type": "uint256"},
    {"name": "takerAmount", "type": "uint256"},
    {"name": "side", "type": "uint8"},
    {"name": "signatureType", "type": "uint8"},
    {"name": "timestamp", "type": "uint256"},
    {"name": "metadata", "type": "bytes32"},
    {"name": "builder", "type": "bytes32"},
]
EIP712_DOMAIN_TYPE = [
    {"name": "name", "type": "string"},
    {"name": "version", "type": "string"},
    {"name": "chainId", "type": "uint256"},
    {"name": "verifyingContract", "type": "address"},
]
POLYMARKET_DOMAIN_NAME = "Polymarket CTF Exchange"
POLYGON_CHAIN_ID = 137
# The exchange that verifies the order, and its domain version, by book
# (docs.polymarket.com/trading/place-orders.md, "Create the Order Typed Data";
# addresses also on docs.polymarket.com/resources/contracts.md, Polygon 137):
# the CTF exchange and the neg risk CTF exchange sign with version "2", a
# Protocol V2 book ("version": "v2" in the market's data, ExchangeV3) with "3".
# The developer names it: route() never guesses which book a token trades on.
POLYMARKET_EXCHANGES: Mapping[str, tuple[str, str]] = {
    "ctf": ("2", "0xE111180000d2663C0091e4f400237545B87B996B"),
    "neg_risk": ("2", "0xe2222d279d744050d28e00520010520000310F59"),
    "protocol_v2": ("3", "0xe3333700cA9d93003F00f0F71f8515005F6c00Aa"),
}
# Side and SignatureType (Structs.sol): BUY 0, SELL 1; EOA 0, POLY_PROXY 1,
# POLY_GNOSIS_SAFE 2, POLY_1271 3 (the docs' Deposit Wallet).
POLYMARKET_SIDES = {"BUY": 0, "SELL": 1}
POLYMARKET_SIGNATURE_TYPES = {"EOA": 0, "POLY_PROXY": 1, "POLY_GNOSIS_SAFE": 2, "POLY_1271": 3}
POLYMARKET_ORDER_TYPES = ("GTC", "GTD", "FOK", "FAK")
# Price, size and amount decimals by tick size (place-orders.md, "Rounding").
POLYMARKET_TICKS: Mapping[Decimal, tuple[int, int, int]] = {
    Decimal("0.1"): (1, 2, 3),
    Decimal("0.01"): (2, 2, 4),
    Decimal("0.005"): (3, 2, 5),
    Decimal("0.0025"): (4, 2, 6),
    Decimal("0.001"): (3, 2, 5),
    Decimal("0.0001"): (4, 2, 6),
}
# Six-decimal base units: "1_000_000 is one pUSD or one share"
# (docs.polymarket.com/migrate/polymarket-v2/contract-integrations.md).
POLYMARKET_DECIMALS = 6
# A size or amount (shares or USD) at or above 10^15 is refused: far past any
# order, and it keeps the arithmetic below exact inside its context, as
# TypeScript's integers are (the SDKs refuse the same orders).
POLYMARKET_MAX_SIZE = Decimal(10) ** 15
_EXACT = Context(prec=60, rounding=ROUND_HALF_EVEN, traps=[InvalidOperation, DivisionByZero, Overflow])
# A GTD order's expiration is Unix seconds at least three minutes ahead
# (place-orders.md); the salt stays within Number.MAX_SAFE_INTEGER.
POLYMARKET_GTD_MIN_SECONDS = 180
MAX_SAFE_INTEGER = 2**53 - 1

ZERO_BYTES32 = "0x" + "00" * 32
_ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")
_BYTES32 = re.compile(r"^0x[0-9a-fA-F]{64}$")
_SIGNATURE = re.compile(r"^0x[0-9a-fA-F]{130}$")


def _decimal(name: str, value: Decimal | str | int) -> Decimal:
    if isinstance(value, float):
        raise RouteError(f"{name}: pass a str or Decimal, not a float ({value!r} is not exact)")
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        raise RouteError(f"{name}: {value!r} is not a number") from None
    if not d.is_finite():
        raise RouteError(f"{name}: {value!r} is not a finite number")
    return d


def _places(d: Decimal) -> int:
    exp = d.normalize().as_tuple().exponent
    return max(0, -exp) if isinstance(exp, int) else 0


def _round_down(d: Decimal, places: int) -> Decimal:
    return d.quantize(Decimal(1).scaleb(-places), rounding=ROUND_DOWN)


def _round_up(d: Decimal, places: int) -> Decimal:
    return d.quantize(Decimal(1).scaleb(-places), rounding=ROUND_UP)


def _usd(d: Decimal, amount_decimals: int) -> Decimal:
    """The docs' third rounding step: a USD amount with more than the amount
    decimals is rounded up to amount + 4 decimals, then down to amount."""
    if _places(d) > amount_decimals:
        d = _round_up(d, amount_decimals + 4)
        if _places(d) > amount_decimals:
            d = _round_down(d, amount_decimals)
    return d


def _units(d: Decimal) -> int:
    return int(d.scaleb(POLYMARKET_DECIMALS).to_integral_exact())


def _address(name: str, value: str) -> str:
    if not isinstance(value, str) or not _ADDRESS.match(value):
        raise RouteError(f"{name}: {value!r} is not a 0x-prefixed 20-byte address")
    return value


def _bytes32(name: str, value: str) -> str:
    if not isinstance(value, str) or not _BYTES32.match(value):
        raise RouteError(f"{name}: {value!r} is not a 0x-prefixed 32-byte hex value")
    return value


def polymarket_amounts(
    side: str, price: Decimal, tick_size: Decimal, order_type: str, *, size: Decimal | None, amount: Decimal | None
) -> tuple[int, int]:
    """makerAmount and takerAmount in six-decimal units, by the docs' rounding:
    a BUY gives USD and takes shares, a SELL the reverse. A limit order (GTC,
    GTD) and a market SELL (FOK, FAK) are sized in shares; a market BUY in USD
    to spend, at most `price` a share."""
    for name, value in (("size", size), ("amount", amount)):
        if value is not None and value >= POLYMARKET_MAX_SIZE:
            raise RouteError(f"{name}: below 10^15, not {value}")
    with localcontext(_EXACT):
        return _polymarket_amounts(side, price, tick_size, order_type, size=size, amount=amount)


def _polymarket_amounts(
    side: str, price: Decimal, tick_size: Decimal, order_type: str, *, size: Decimal | None, amount: Decimal | None
) -> tuple[int, int]:
    price_dec, size_dec, amount_dec = POLYMARKET_TICKS[tick_size]
    market_buy = order_type in ("FOK", "FAK") and side == "BUY"
    if market_buy:
        if amount is None or size is not None:
            raise RouteError("a market BUY (FOK, FAK) is sized by amount, the USD to spend, not size")
        maker = _round_down(amount, size_dec)
        if maker <= 0:
            raise RouteError(f"amount {amount} rounds to nothing at {size_dec} decimals")
        taker = _usd(maker / price, amount_dec)
    else:
        if size is None or amount is not None:
            raise RouteError("this order is sized by size, the shares; amount is for a market BUY only")
        shares = _round_down(size, size_dec)
        if shares <= 0:
            raise RouteError(f"size {size} rounds to nothing at {size_dec} decimals")
        usd = _usd(shares * price, amount_dec)
        maker, taker = (usd, shares) if side == "BUY" else (shares, usd)
    if price_dec < _places(price):
        raise RouteError(f"price {price} has more than the tick's {price_dec} decimals")
    return _units(maker), _units(taker)


@dataclass(frozen=True)
class PolymarketOrder:
    """An unsigned Polymarket V2 order. Sign `typed_data` (EIP-712, the
    `Order` primary type) with the signer's wallet, then post
    `post_body(signature, owner)` to the CLOB's POST /order with your own
    CLOB credentials. Nothing here was signed or sent."""

    typed_data: dict[str, Any]
    order_type: str
    expiration: int
    side: str

    @property
    def message(self) -> dict[str, Any]:
        return self.typed_data["message"]

    def post_body(self, signature: str, owner: str, *, defer_exec: bool = False, post_only: bool | None = None) -> dict[str, Any]:
        """The JSON body of POST /order (place-orders.md): the order with its
        signature, amounts and timestamp as strings, the salt a number, the
        side a word; `owner` is your CLOB API key's id. orderType and
        expiration are not part of what was signed."""
        if not isinstance(signature, str) or not _SIGNATURE.match(signature):
            raise RouteError("signature: a 0x-prefixed 65-byte signature over typed_data")
        if not isinstance(owner, str) or not owner:
            raise RouteError("owner: your CLOB API key's id")
        m = self.message
        body: dict[str, Any] = {
            "deferExec": defer_exec,
            "order": {
                "builder": m["builder"],
                "expiration": str(self.expiration),
                "maker": m["maker"],
                "makerAmount": str(m["makerAmount"]),
                "metadata": m["metadata"],
                "salt": m["salt"],
                "side": self.side,
                "signature": signature,
                "signatureType": m["signatureType"],
                "signer": m["signer"],
                "takerAmount": str(m["takerAmount"]),
                "timestamp": str(m["timestamp"]),
                "tokenId": str(m["tokenId"]),
            },
            "orderType": self.order_type,
            "owner": owner,
        }
        if post_only is not None:
            body["postOnly"] = post_only
        return body


def polymarket_order(
    *,
    exchange: str,
    token_id: str | int,
    side: str,
    price: Decimal | str,
    tick_size: Decimal | str,
    maker: str,
    size: Decimal | str | None = None,
    amount: Decimal | str | None = None,
    order_type: str = "GTC",
    signature_type: str | int = "EOA",
    signer: str | None = None,
    builder: str | None = None,
    metadata: str | None = None,
    expiration: int | None = None,
    salt: int | None = None,
    timestamp_ms: int | None = None,
) -> PolymarketOrder:
    """An unsigned Polymarket V2 order (ARCHITECTURE 13.3).

    exchange: the book's exchange, which sets the EIP-712 domain: "ctf",
    "neg_risk" (both domain version "2") or "protocol_v2" (a "v2" book,
    version "3"). token_id: the outcome's asset id. price: the limit price,
    on the tick; for a market BUY the most you pay a share. size: shares (a
    limit order, a market SELL). amount: USD to spend (a market BUY only).
    tick_size: the book's tick size. maker: the address that funds the order.
    signer: the address that signs, the maker itself for an EOA (the default)
    or the owner of the proxy or Safe. builder: your Polymarket builder code
    (bytes32), carried in the signed order; omitted, the order carries the
    zero code, none. order_type: GTC, GTD (expiration in Unix seconds, at
    least three minutes ahead), FOK or FAK."""
    ex = POLYMARKET_EXCHANGES.get(exchange)
    if ex is None:
        raise RouteError(f"exchange: one of {sorted(POLYMARKET_EXCHANGES)}, the book's exchange (no default)")
    version, verifying_contract = ex
    side = side.upper() if isinstance(side, str) else side
    if side not in POLYMARKET_SIDES:
        raise RouteError("side: BUY or SELL")
    if order_type not in POLYMARKET_ORDER_TYPES:
        raise RouteError(f"order_type: one of {', '.join(POLYMARKET_ORDER_TYPES)}")
    tick = _decimal("tick_size", tick_size)
    if tick not in POLYMARKET_TICKS:
        raise RouteError(f"tick_size: one of {', '.join(str(t) for t in POLYMARKET_TICKS)}, the book's tick size")
    p = _decimal("price", price)
    if p % tick != 0 or p < tick or p > 1 - tick:
        raise RouteError(f"price {p} is not on the {tick} tick between {tick} and {1 - tick}")
    shares = None if size is None else _decimal("size", size)
    usd = None if amount is None else _decimal("amount", amount)
    maker_amount, taker_amount = polymarket_amounts(side, p, tick, order_type, size=shares, amount=usd)

    sig_type = POLYMARKET_SIGNATURE_TYPES.get(signature_type) if isinstance(signature_type, str) else signature_type
    if sig_type not in (0, 1, 2, 3) or isinstance(sig_type, bool):
        raise RouteError(f"signature_type: one of {sorted(POLYMARKET_SIGNATURE_TYPES)} or 0 to 3")
    if sig_type == 3:
        raise RouteError(
            "signature_type POLY_1271 (a Deposit Wallet): its order is signed as an ERC-7739 TypedDataSign wrapper, "
            "which route() does not build; sign it with Polymarket's own client"
        )
    _address("maker", maker)
    if signer is None:
        if sig_type != 0:
            raise RouteError("signer: the address that owns the proxy or Safe and signs (required unless EOA)")
        signer = maker
    _address("signer", signer)
    if sig_type == 0 and signer.lower() != maker.lower():
        raise RouteError("an EOA order is signed by its maker: signer must equal maker")

    token = str(token_id)
    if not token.isdigit() or int(token) >= 2**256:
        raise RouteError("token_id: the outcome's asset id, a decimal uint256")
    code = ZERO_BYTES32 if builder is None else _bytes32("builder", builder)
    meta = ZERO_BYTES32 if metadata is None else _bytes32("metadata", metadata)

    ts = int(time.time() * 1000) if timestamp_ms is None else timestamp_ms
    if not isinstance(ts, int) or isinstance(ts, bool) or ts <= 0:
        raise RouteError("timestamp_ms: Unix milliseconds")
    if order_type == "GTD":
        if not isinstance(expiration, int) or isinstance(expiration, bool) or expiration < ts // 1000 + POLYMARKET_GTD_MIN_SECONDS:
            raise RouteError("expiration: a GTD order's Unix seconds, at least three minutes after the order's timestamp")
        exp = expiration
    else:
        if expiration not in (None, 0):
            raise RouteError(f"expiration: only a GTD order has one; a {order_type} order sends 0")
        exp = 0
    s = secrets.randbelow(MAX_SAFE_INTEGER) if salt is None else salt
    if not isinstance(s, int) or isinstance(s, bool) or not 0 <= s <= MAX_SAFE_INTEGER:
        raise RouteError("salt: an integer from 0 to 2**53 - 1")

    typed_data = {
        "types": {"EIP712Domain": EIP712_DOMAIN_TYPE, "Order": POLYMARKET_ORDER_TYPE},
        "primaryType": "Order",
        "domain": {"name": POLYMARKET_DOMAIN_NAME, "version": version, "chainId": POLYGON_CHAIN_ID, "verifyingContract": verifying_contract},
        "message": {
            "salt": s,
            "maker": maker,
            "signer": signer,
            "tokenId": int(token),
            "makerAmount": maker_amount,
            "takerAmount": taker_amount,
            "side": POLYMARKET_SIDES[side],
            "signatureType": sig_type,
            "timestamp": ts,
            "metadata": meta,
            "builder": code,
        },
    }
    return PolymarketOrder(typed_data=typed_data, order_type=order_type, expiration=exp, side=side)


# --- DFlow -------------------------------------------------------------------

# The Trading API that returns the unsigned transaction: GET /order on
# https://quote-api.dflow.net (pond.dflow.net/get-started/endpoints.md), with
# the developer's own key in the x-api-key header ("All calls to the
# production endpoints must use an API key", pond.dflow.net/get-started/api-key.md).
DFLOW_TRADING_API = "https://quote-api.dflow.net"
DFLOW_API_KEY_HEADER = "x-api-key"
# platformFeeScale: "Optional platform fee scale for World prediction market
# swaps and async prediction market swaps, with 3 decimals ... Must be >= 0
# and < 1000. For example, a value of 50 means 0.050." platformFeeBps: a fixed
# fee in basis points, for spot trades (pond.dflow.net/spot/trading/platform-fees.md).
DFLOW_FEE_SCALE_MAX = 999
DFLOW_FEE_BPS_MAX = 10_000
DFLOW_FEE_MODES = ("outputMint", "inputMint")
_BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _solana_address(name: str, value: str) -> str:
    """A base58 Solana address: 32 bytes once decoded."""
    if not isinstance(value, str) or not 32 <= len(value) <= 44 or any(c not in _BASE58 for c in value):
        raise RouteError(f"{name}: {value!r} is not a base58 Solana address")
    n = 0
    for c in value:
        n = n * 58 + _BASE58.index(c)
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    raw = b"\x00" * (len(value) - len(value.lstrip("1"))) + raw
    if len(raw) != 32:
        raise RouteError(f"{name}: {value!r} does not decode to 32 bytes")
    return value


@dataclass(frozen=True)
class DFlowOrderRequest:
    """The request that returns an unsigned DFlow transaction: GET `url` with
    `params` and your own DFlow key in the x-api-key header. The response's
    `transaction` (base64) is for your user to sign and submit. Nothing was
    sent: route() never calls DFlow."""

    url: str
    params: dict[str, str] = field(default_factory=dict)
    api_key_header: str = DFLOW_API_KEY_HEADER

    @property
    def full_url(self) -> str:
        return f"{self.url}?{urlencode(self.params)}"


def dflow_order(
    *,
    input_mint: str,
    output_mint: str,
    amount: int,
    user_public_key: str,
    slippage_bps: int | str | None = None,
    prediction_market_slippage_bps: int | None = None,
    platform_fee_scale: int | None = None,
    platform_fee_bps: int | None = None,
    platform_fee_mode: str | None = None,
    fee_account: str | None = None,
    base_url: str = DFLOW_TRADING_API,
) -> DFlowOrderRequest:
    """The DFlow order request for a trade of tokenized Kalshi outcome tokens
    (or any DFlow trade), carrying the developer's own fee (ARCHITECTURE 13.3).

    amount: the input amount in the input mint's base units. user_public_key:
    your user's wallet, so the response carries the transaction to sign.
    platform_fee_scale: your fee for a prediction market swap, 0 to 999 in
    thousandths (DFlow's platformFeeScale; its docs give no formula). Or
    platform_fee_bps: a fixed fee in basis points, DFlow's spot fee. Either
    needs fee_account, your token account for the fee mint (the stablecoin
    for a prediction market swap), which must exist before the trade. With no
    fee, none is sent."""
    params: dict[str, str] = {
        "inputMint": _solana_address("input_mint", input_mint),
        "outputMint": _solana_address("output_mint", output_mint),
    }
    if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
        raise RouteError("amount: a positive integer, in the input mint's base units")
    params["amount"] = str(amount)
    params["userPublicKey"] = _solana_address("user_public_key", user_public_key)
    if slippage_bps is not None:
        if slippage_bps != "auto" and (not isinstance(slippage_bps, int) or isinstance(slippage_bps, bool) or not 0 <= slippage_bps <= 65535):
            raise RouteError('slippage_bps: 0 to 65535, or "auto"')
        params["slippageBps"] = str(slippage_bps)
    if prediction_market_slippage_bps is not None:
        if not isinstance(prediction_market_slippage_bps, int) or isinstance(prediction_market_slippage_bps, bool) or not 0 <= prediction_market_slippage_bps <= 65535:
            raise RouteError("prediction_market_slippage_bps: 0 to 65535")
        params["predictionMarketSlippageBps"] = str(prediction_market_slippage_bps)
    if platform_fee_scale is not None and platform_fee_bps is not None:
        raise RouteError("platform_fee_scale (a prediction market swap) or platform_fee_bps (spot), not both")
    fee = 0
    if platform_fee_scale is not None:
        if not isinstance(platform_fee_scale, int) or isinstance(platform_fee_scale, bool) or not 0 <= platform_fee_scale <= DFLOW_FEE_SCALE_MAX:
            raise RouteError(f"platform_fee_scale: 0 to {DFLOW_FEE_SCALE_MAX}, in thousandths (50 is 0.050)")
        fee = platform_fee_scale
        if fee:
            params["platformFeeScale"] = str(fee)
    if platform_fee_bps is not None:
        if not isinstance(platform_fee_bps, int) or isinstance(platform_fee_bps, bool) or not 0 <= platform_fee_bps <= DFLOW_FEE_BPS_MAX:
            raise RouteError(f"platform_fee_bps: 0 to {DFLOW_FEE_BPS_MAX}")
        fee = platform_fee_bps
        if fee:
            params["platformFeeBps"] = str(fee)
    if fee and fee_account is None:
        raise RouteError("fee_account: your token account for the fee mint; DFlow requires it with a fee")
    if not fee and fee_account is not None:
        raise RouteError("fee_account without a fee: DFlow collects nothing, so send neither")
    if fee_account is not None:
        params["feeAccount"] = _solana_address("fee_account", fee_account)
    if platform_fee_mode is not None:
        if platform_fee_mode not in DFLOW_FEE_MODES:
            raise RouteError(f"platform_fee_mode: one of {', '.join(DFLOW_FEE_MODES)}")
        params["platformFeeMode"] = platform_fee_mode
    if not isinstance(base_url, str) or not base_url.startswith("https://"):
        raise RouteError("base_url: an https URL of DFlow's Trading API")
    return DFlowOrderRequest(url=base_url.rstrip("/") + "/order", params=params)


# --- route -------------------------------------------------------------------

ROUTE_VENUES = ("polymarket", "kalshi_dflow", "hyperliquid")


def route(venue: str, **order: Any) -> PolymarketOrder | DFlowOrderRequest | HyperliquidOrder:
    """An unsigned order for venue ("polymarket", "kalshi_dflow" or
    "hyperliquid", a HIP-4 outcome), with the developer's own builder code or
    fee: see polymarket_order, dflow_order and hyperliquid_order for the
    fields. It never signs, never sends, and takes no private key."""
    if venue == "polymarket":
        return polymarket_order(**order)
    if venue == "kalshi_dflow":
        return dflow_order(**order)
    if venue == "hyperliquid":
        from .route_hyperliquid import hyperliquid_order

        return hyperliquid_order(**order)
    raise RouteError(f"venue: one of {', '.join(ROUTE_VENUES)}")


__all__ = [
    "DFLOW_TRADING_API",
    "POLYMARKET_EXCHANGES",
    "ROUTE_VENUES",
    "DFlowOrderRequest",
    "PolymarketOrder",
    "RouteError",
    "dflow_order",
    "polymarket_amounts",
    "polymarket_order",
    "route",
]
