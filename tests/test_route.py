"""sk.route: unsigned orders, the developer's own code, no key taken."""

from __future__ import annotations

import inspect
import re
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

import pytest
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak

import skewtape
from skewtape import geoblock
from skewtape.route_hyperliquid import (
    HyperliquidApproveBuilderFee,
    HyperliquidOrder,
    hyperliquid_approve_builder_fee,
    hyperliquid_order,
)
from skewtape.route import (
    POLYMARKET_EXCHANGES,
    POLYMARKET_ORDER_TYPE,
    ZERO_BYTES32,
    DFlowOrderRequest,
    PolymarketOrder,
    RouteError,
    dflow_order,
    polymarket_order,
    route,
)

TS = 1_794_650_000_000  # Unix milliseconds, a fixed order time
# A builder code and Solana accounts made up for the tests (32 bytes of 0x01,
# 0x02 and 0x03, base58): none is anyone's. USDC is the mint DFlow's docs name.
BUILDER = "0x" + "5e" * 32
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
OUTCOME = "4vJ9JU1bJJE96FWSJKvHsmmFADCg4gpZQff4P3bkLKi"
USER = "8qbHbw2BbbTHBW1sbeqakYXVKRQM8Ne7pLK7m6CVfeR"
FEES = "CktRuQ2mttgRGkXJtyksdKHjUdc2C4TgDzyB98oEzy8"


def order(**overrides: object) -> PolymarketOrder:
    fields: dict[str, object] = {
        "exchange": "ctf", "token_id": "71321045679252212594626385532706912750332728571942532289631379312455583992563",
        "side": "BUY", "price": "0.52", "size": "10", "tick_size": "0.01",
        "maker": "0x" + "11" * 20, "salt": 42, "timestamp_ms": TS,
    }
    fields.update(overrides)
    return polymarket_order(**fields)  # type: ignore[arg-type]


def sig_hex(signed: object) -> str:
    return "0x" + bytes(signed.signature).hex()  # type: ignore[attr-defined]


@pytest.mark.parametrize("exchange", sorted(POLYMARKET_EXCHANGES))
@pytest.mark.parametrize("builder", [None, BUILDER])
def test_signature_verifies_with_a_test_key(exchange: str, builder: str | None) -> None:
    """The typed data route() returns is what a wallet signs: a key made in
    this test signs it, and the signature recovers to the maker, on each
    exchange's domain, with and without a builder code."""
    acct = Account.create()  # a throwaway key, never outside this test
    o = order(exchange=exchange, maker=acct.address, builder=builder)
    signed = Account.sign_typed_data(acct.key, full_message=o.typed_data)
    assert Account.recover_message(encode_typed_data(full_message=o.typed_data), signature=signed.signature) == acct.address
    version, contract = POLYMARKET_EXCHANGES[exchange]
    assert o.typed_data["domain"] == {"name": "Polymarket CTF Exchange", "version": version, "chainId": 137, "verifyingContract": contract}
    assert o.message["builder"] == (builder or ZERO_BYTES32)
    # Another domain, or another builder, is another digest: the signature
    # binds both.
    other = order(exchange=exchange, maker=acct.address, builder="0x" + "77" * 32)
    assert Account.recover_message(encode_typed_data(full_message=other.typed_data), signature=signed.signature) != acct.address


# The EIP-712 digest of one order on each exchange, pinned in both SDKs'
# tests (test/route.test.ts) so the two build the same order.
DIGESTS = {
    "ctf": "0xd01cab99a32572b67cdd22ea38047d898bf0d5095142eec629d41d99d379987d",
    "neg_risk": "0x30a335287d830ace01ac9304bda470bba4e52c5893fe9d98188a26b16f73e93a",
    "protocol_v2": "0x84157052c3d72f0110299420b613fd0c6aabe93536fc94db45fd971c26252063",
}


@pytest.mark.parametrize("exchange", sorted(DIGESTS))
def test_digest_is_the_typescript_sdks(exchange: str) -> None:
    m = encode_typed_data(full_message=order(exchange=exchange, builder=BUILDER).typed_data)
    assert "0x" + keccak(b"\x19" + m.version + m.header + m.body).hex() == DIGESTS[exchange]


def test_order_type_is_the_exchanges() -> None:
    """The Order type hashes to the exchange's ORDER_TYPEHASH (ctf-exchange-v2
    @ 5c65f2d, Structs.sol), field for field."""
    encoded = "Order(" + ",".join(f"{f['type']} {f['name']}" for f in POLYMARKET_ORDER_TYPE) + ")"
    assert "0x" + keccak(text=encoded).hex() == "0xbb86318a2138f5fa8ae32fbe8e659f8fcf13cc6ae4014a707893055433818589"


@pytest.mark.parametrize(
    ("side", "order_type", "price", "tick", "size", "amount", "maker_amount", "taker_amount"),
    [
        # The docs' examples (docs.polymarket.com/trading/place-orders.md).
        ("BUY", "GTC", "0.52", "0.01", "10", None, 5_200_000, 10_000_000),
        ("BUY", "FOK", "0.52", "0.01", None, "10", 10_000_000, 19_230_700),
        # A SELL gives shares and takes USD.
        ("SELL", "GTC", "0.52", "0.01", "10", None, 10_000_000, 5_200_000),
        ("SELL", "FAK", "0.47", "0.01", "3.3", None, 3_300_000, 1_551_000),
        # Shares round down to the size decimals.
        ("BUY", "GTC", "0.52", "0.01", "10.559", None, 5_486_000, 10_550_000),
        # A USD amount past the amount decimals: up at +4, then down.
        ("BUY", "GTD", "0.333", "0.001", "1.01", None, 336_330, 1_010_000),
        ("BUY", "FOK", "0.7", "0.1", None, "1", 1_000_000, 1_428_000),
        # A market BUY's amount rounds down to the size decimals too.
        ("BUY", "FAK", "0.52", "0.01", None, "10.555", 10_550_000, 20_288_400),
    ],
)
def test_amounts(side: str, order_type: str, price: str, tick: str, size: str | None, amount: str | None, maker_amount: int, taker_amount: int) -> None:
    extra = {"expiration": TS // 1000 + 3600} if order_type == "GTD" else {}
    o = order(side=side, order_type=order_type, price=price, tick_size=tick, size=size, amount=amount, **extra)
    assert (o.message["makerAmount"], o.message["takerAmount"]) == (maker_amount, taker_amount)
    assert o.message["side"] == (0 if side == "BUY" else 1)


def test_post_body_is_the_docs_shape() -> None:
    o = order(builder=BUILDER, order_type="GTD", expiration=TS // 1000 + 600)
    sig = "0x" + "ab" * 65
    body = o.post_body(signature=sig, owner="api-key-id", post_only=True)
    assert set(body) == {"deferExec", "order", "orderType", "owner", "postOnly"}
    assert body["orderType"] == "GTD" and body["owner"] == "api-key-id" and body["deferExec"] is False
    assert body["order"] == {
        "builder": BUILDER, "expiration": str(TS // 1000 + 600), "maker": "0x" + "11" * 20, "makerAmount": "5200000",
        "metadata": ZERO_BYTES32, "salt": 42, "side": "BUY", "signature": sig, "signatureType": 0,
        "signer": "0x" + "11" * 20, "takerAmount": "10000000", "timestamp": str(TS),
        "tokenId": "71321045679252212594626385532706912750332728571942532289631379312455583992563",
    }
    # orderType and expiration are not signed.
    assert "expiration" not in o.message and "orderType" not in o.message
    for bad in ("0x12", "ab" * 65, None):
        with pytest.raises(RouteError):
            o.post_body(signature=bad, owner="k")  # type: ignore[arg-type]
    with pytest.raises(RouteError):
        o.post_body(signature=sig, owner="")


def test_no_default_code() -> None:
    """Omitting the builder sends none: the zero code, the docs' default. No
    other code exists in the package (test_no_skewtape_values)."""
    assert order().message["builder"] == ZERO_BYTES32
    assert order().message["metadata"] == ZERO_BYTES32
    assert "platformFeeScale" not in dflow_order(input_mint=USDC, output_mint=OUTCOME, amount=1, user_public_key=USER).params


def test_signers_and_proxies() -> None:
    proxy = order(signature_type="POLY_PROXY", maker="0x" + "22" * 20, signer="0x" + "33" * 20)
    assert proxy.message["signatureType"] == 1 and proxy.message["signer"] == "0x" + "33" * 20
    assert order(signature_type=2, signer="0x" + "33" * 20).message["signatureType"] == 2
    with pytest.raises(RouteError, match="signer"):
        order(signature_type="POLY_GNOSIS_SAFE")
    with pytest.raises(RouteError, match="signer must equal maker"):
        order(signer="0x" + "33" * 20)
    with pytest.raises(RouteError, match="ERC-7739"):
        order(signature_type="POLY_1271")


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"exchange": "v2"}, "exchange"),
        ({"side": "HOLD"}, "side"),
        ({"order_type": "IOC"}, "order_type"),
        ({"tick_size": "0.02"}, "tick_size"),
        ({"price": "0.525"}, "tick"),
        ({"price": "0.523", "tick_size": "0.005"}, "not on the 0.005 tick"),
        ({"price": "0"}, "tick"),
        ({"price": "1"}, "tick"),
        ({"price": 0.52}, "float"),
        ({"price": "abc"}, "number"),
        ({"price": "NaN"}, "finite"),
        ({"size": None}, "sized by size"),
        ({"size": "0.001"}, "rounds to nothing"),
        ({"size": "1000000000000000"}, "below 10\\^15"),
        ({"size": "1e27"}, "below 10\\^15"),
        ({"order_type": "FOK", "size": None, "amount": "1000000000000000.5"}, "below 10\\^15"),
        ({"order_type": "FOK", "size": "10"}, "amount"),
        ({"amount": "5"}, "amount is for a market BUY"),
        ({"maker": "0x123"}, "maker"),
        ({"builder": "0x1234"}, "builder"),
        ({"builder": "skewtape"}, "builder"),
        ({"metadata": "0x" + "zz" * 32}, "metadata"),
        ({"token_id": "0x12"}, "token_id"),
        ({"token_id": str(2**256)}, "token_id"),
        ({"salt": -1}, "salt"),
        ({"salt": 2**53}, "salt"),
        ({"timestamp_ms": 0}, "timestamp_ms"),
        ({"expiration": 5}, "only a GTD"),
        ({"order_type": "GTD"}, "expiration"),
        ({"order_type": "GTD", "expiration": TS // 1000 + 179}, "three minutes"),
        ({"signature_type": 7}, "signature_type"),
        ({"signature_type": True}, "signature_type"),
    ],
)
def test_refusals(overrides: dict[str, object], match: str) -> None:
    with pytest.raises(RouteError, match=match):
        order(**overrides)


def test_salt_and_timestamp_defaults() -> None:
    o = polymarket_order(exchange="ctf", token_id=1, side="sell", price="0.5", size="1", tick_size="0.1", maker="0x" + "11" * 20)
    assert 0 <= o.message["salt"] < 2**53 and o.message["timestamp"] > TS
    assert o.side == "SELL"


def test_dflow_request() -> None:
    req = dflow_order(
        input_mint=USDC, output_mint=OUTCOME, amount=25_000_000, user_public_key=USER, slippage_bps="auto",
        prediction_market_slippage_bps=150, platform_fee_scale=50, fee_account=FEES,
    )
    assert isinstance(req, DFlowOrderRequest)
    assert req.url == "https://quote-api.dflow.net/order" and req.api_key_header == "x-api-key"
    assert req.params == {
        "inputMint": USDC, "outputMint": OUTCOME, "amount": "25000000", "userPublicKey": USER, "slippageBps": "auto",
        "predictionMarketSlippageBps": "150", "platformFeeScale": "50", "feeAccount": FEES,
    }
    q = parse_qs(urlparse(req.full_url).query)
    assert q["platformFeeScale"] == ["50"] and q["feeAccount"] == [FEES]
    spot = dflow_order(input_mint=USDC, output_mint=OUTCOME, amount=1, user_public_key=USER, platform_fee_bps=25, fee_account=FEES, platform_fee_mode="inputMint")
    assert spot.params["platformFeeBps"] == "25" and spot.params["platformFeeMode"] == "inputMint"
    zero = dflow_order(input_mint=USDC, output_mint=OUTCOME, amount=1, user_public_key=USER, platform_fee_scale=0)
    assert "platformFeeScale" not in zero.params and "feeAccount" not in zero.params


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"platform_fee_scale": 1000, "fee_account": FEES}, "0 to 999"),
        ({"platform_fee_scale": -1, "fee_account": FEES}, "0 to 999"),
        ({"platform_fee_bps": 10_001, "fee_account": FEES}, "platform_fee_bps"),
        ({"platform_fee_scale": 5, "platform_fee_bps": 5, "fee_account": FEES}, "not both"),
        ({"platform_fee_scale": 5}, "fee_account"),
        ({"fee_account": FEES}, "without a fee"),
        ({"platform_fee_scale": 5, "fee_account": "0x" + "11" * 20}, "base58"),
        ({"amount": 0}, "amount"),
        ({"amount": 1.5}, "amount"),
        ({"input_mint": "abc"}, "base58"),
        ({"user_public_key": "1" * 44}, "32 bytes"),
        ({"slippage_bps": "max"}, "slippage_bps"),
        ({"prediction_market_slippage_bps": 70_000}, "prediction_market_slippage_bps"),
        ({"platform_fee_mode": "usdc", "platform_fee_scale": 5, "fee_account": FEES}, "platform_fee_mode"),
        ({"base_url": "http://quote-api.dflow.net"}, "https"),
    ],
)
def test_dflow_refusals(overrides: dict[str, object], match: str) -> None:
    fields: dict[str, object] = {"input_mint": USDC, "output_mint": OUTCOME, "amount": 1, "user_public_key": USER}
    fields.update(overrides)
    with pytest.raises(RouteError, match=match):
        dflow_order(**fields)  # type: ignore[arg-type]


def test_route_dispatches() -> None:
    assert isinstance(route("polymarket", exchange="ctf", token_id=1, side="BUY", price="0.5", size="1", tick_size="0.1", maker="0x" + "11" * 20), PolymarketOrder)
    assert isinstance(route("kalshi_dflow", input_mint=USDC, output_mint=OUTCOME, amount=1, user_public_key=USER), DFlowOrderRequest)
    with pytest.raises(RouteError, match="venue"):
        route("kalshi", ticker="X")
    sk = skewtape.Skewtape(api_key="test-key")
    assert sk.route is route and sk.geoblock is geoblock
    sk.close()


# A parameter that could carry a key: private keys, seeds, mnemonics,
# passwords; "key" alone too, but for a public key (DFlow's userPublicKey).
_KEYLIKE = re.compile(r"private|secret|mnemonic|seed|passphrase|password|wallet|(?<!public_)key", re.IGNORECASE)


def test_no_private_key_parameter() -> None:
    """route never takes a key: no parameter of the routing surface is named
    like one, and an unknown argument, a private key above all, is refused."""
    surface = [
        route, polymarket_order, dflow_order, PolymarketOrder.post_body, geoblock.polymarket, skewtape.Skewtape.route,
        hyperliquid_order, hyperliquid_approve_builder_fee, HyperliquidOrder.post_body, HyperliquidApproveBuilderFee.post_body,
    ]
    for fn in surface:
        for name in inspect.signature(fn).parameters:
            assert not _KEYLIKE.search(name), f"{fn.__qualname__}({name}): a parameter named like a key"
    with pytest.raises(TypeError, match="private_key"):
        route("polymarket", private_key="0x" + "01" * 32)
    with pytest.raises(TypeError, match="private_key"):
        polymarket_order(private_key="0x" + "01" * 32)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        route("hyperliquid", private_key="0x" + "01" * 32)
    assert Decimal("0.52") == Decimal(order().message["makerAmount"]) / Decimal(10_000_000)
