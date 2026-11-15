"""sk.route for Hyperliquid's HIP-4 outcomes (E21-T3): the order the official
SDK would sign, the developer's own builder, nothing signed or sent."""

from __future__ import annotations

import json
import random
import time
from pathlib import Path

import msgpack
import pytest
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak

import skewtape
from skewtape._keccak import keccak256
from skewtape._msgpack import packb
from skewtape.route import RouteError, route
from skewtape.route_hyperliquid import (
    HYPERLIQUID_EXCHANGE_URL,
    HYPERLIQUID_TESTNET_EXCHANGE_URL,
    eip712_digest,
    hyperliquid_action_hash,
    hyperliquid_approve_builder_fee,
    hyperliquid_l1_typed_data,
    hyperliquid_order,
    hyperliquid_outcome_asset,
)

VECTORS = json.loads((Path(__file__).parent / "hyperliquid_vectors.json").read_text())
# A builder made up for the tests (20 bytes of 0xab), never a real one.
BUILDER = "0x" + "ab" * 20
NONCE = 1_794_650_000_000

# Pinned for the TypeScript SDK's tests, which must produce the same bytes.
PINNED = {
    "sell_with_builder": (
        dict(outcome=96, side=0, is_buy=False, price="0.55", size="20", builder=BUILDER, builder_fee=10, nonce=1794650000000),
        "0x7e480cf09a96c267d6a302d5559b3121902d7f6641c47eb7ef0f020d065b4a28",
        "0x4189e1e75bcc6b2af1b6cfb0841f90d75a606c5e5d8bfd6d5beed18db8ae58f6",
    ),
    "buy_no_builder": (
        dict(outcome=96, side=1, is_buy=True, price="0.45", size="12.5", tif="Ioc", nonce=1794650000001),
        "0xfc89abfb3108cf57b9229bcb2ff4fc0179858ceb9f834711fc32067487da54f7",
        "0x01611ff2bc29687ab9a6ebe03a6e3a4a5af70206514e3bc84c00c0d88e935c22",
    ),
    "cloid_vault_expires_testnet": (
        dict(
            outcome=1234, side=0, is_buy=True, price="0.12345", size="3", cloid="0x000000000000000000000000000000FF",
            vault_address="0x1719884eb866cb12b2287399b15f7db5e7d775ea", expires_after=1794650060000, mainnet=False,
            nonce=1794650000002, builder=BUILDER, builder_fee=1000,
        ),
        "0xfb266752fc0436f2e6c72c0d99c75f0de3835920c82cd5a8ba1a3ebea7471a3b",
        "0x3a5f4c962445e289b33d875e41831bc5983c8ac82532366c7fcfc3bb0a976078",
    ),
}
APPROVE_DIGEST = "0x579823df7a23b447738331dd9d5dcb439feb835ac98fd9e1b0abb7b5866f5a9c"


def _digest(typed: dict) -> str:
    s = encode_typed_data(full_message=typed)
    return "0x" + keccak(b"\x19" + s.version + s.header + s.body).hex()


def _reference_hash(action: dict, nonce: int, vault: str | None, expires: int | None) -> str:
    """signing.py's action_hash, with the msgpack and eth_utils it uses."""
    data = msgpack.packb(action) + nonce.to_bytes(8, "big")
    data += b"\x00" if vault is None else b"\x01" + bytes.fromhex(vault[2:])
    if expires is not None:
        data += b"\x00" + expires.to_bytes(8, "big")
    return "0x" + keccak(data).hex()


def test_keccak_and_msgpack_match_their_references() -> None:
    """The package's own Keccak-256 and MessagePack, written so it adds no
    runtime dependency, give eth_utils' and msgpack's bytes."""
    assert keccak256(b"").hex() == "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470"
    rng = random.Random(3)  # seeded, so a failure reproduces
    for n in [*range(300), 543, 544, 545, 1000]:
        data = rng.randbytes(n)
        assert keccak256(data) == keccak(data), n
    values = [
        None, True, False, 0, 127, 128, 255, 256, 65535, 65536, 2**32 - 1, 2**32, 2**63, -1, -32, -33, -128, -129,
        -32768, -32769, -(2**31), -(2**31) - 1, -(2**63), "", "a" * 31, "a" * 32, "a" * 255, "a" * 256, "a" * 65536, "é",
        [], list(range(15)), list(range(16)), list(range(70_000)), {}, {str(i): i for i in range(15)}, {str(i): i for i in range(16)},
    ]
    for v in values:
        assert packb(v) == msgpack.packb(v), repr(v)[:40]
    rng = random.Random(4)
    for _ in range(200):
        v = {"type": "order", "orders": [{"a": rng.randrange(2**40), "b": rng.random() < 0.5, "p": str(rng.random())[:7]}], "x": [rng.randrange(-(2**40), 2**40)]}
        assert packb(v) == msgpack.packb(v)
    for bad in (1.5, b"x", {1: 2}, 2**64, -(2**63) - 1):
        with pytest.raises((TypeError, OverflowError)):
            packb(bad)


def test_official_sdk_vectors() -> None:
    """The action hash, the phantom agent and the user-signed domain give the
    official SDK's own test signatures (its signing_test.py), byte for byte."""
    wallet = Account.from_key(VECTORS["key"])
    for c in VECTORS["connection_ids"]:
        assert "0x" + hyperliquid_action_hash(c["action"], c["nonce"], c["vault"]).hex() == c["connection_id"], c["test"]
    for v in VECTORS["l1_signatures"]:
        typed = hyperliquid_l1_typed_data(hyperliquid_action_hash(v["action"], v["nonce"], v["vault"]), mainnet=v["mainnet"])
        sig = wallet.sign_message(encode_typed_data(full_message=typed))
        assert (sig.r, sig.s, sig.v) == (int(v["r"], 16), int(v["s"], 16), v["v"]), (v["test"], v["mainnet"])
    for u in VECTORS["user_signed"]:
        typed = hyperliquid_approve_builder_fee(builder=BUILDER, max_fee_rate="0.01%", signature_chain_id=u["signature_chain_id"], nonce=1).typed_data
        typed["types"] = {"EIP712Domain": typed["types"]["EIP712Domain"], u["primary_type"]: u["types"]}
        typed["primaryType"], typed["message"] = u["primary_type"], u["message"]
        sig = wallet.sign_message(encode_typed_data(full_message=typed))
        assert (sig.r, sig.s, sig.v) == (int(u["r"], 16), int(u["s"], 16), u["v"]), u["test"]
        # The package's own digest is the one the official signature signs.
        assert eip712_digest(typed) == _digest(typed)
        raw = wallet.unsafe_sign_hash(bytes.fromhex(eip712_digest(typed)[2:]))
        assert (raw.r, raw.s, raw.v) == (int(u["r"], 16), int(u["s"], 16), u["v"]), u["test"]


def test_an_outcome_order() -> None:
    """A sell of #960 with the developer's builder: asset 100_000_000 + 960,
    the wire the official SDK builds (keys in its order, the builder last and
    lowercased), the reference action hash, and the phantom agent on mainnet."""
    o = route("hyperliquid", outcome=96, side=0, is_buy=False, price="0.5500", size="20.0", builder=BUILDER.upper().replace("0X", "0x"), builder_fee=10, nonce=NONCE)
    assert o.action == {
        "type": "order",
        "orders": [{"a": 100_000_960, "b": False, "p": "0.55", "s": "20", "r": False, "t": {"limit": {"tif": "Gtc"}}}],
        "grouping": "na",
        "builder": {"b": BUILDER, "f": 10},
    }
    assert list(o.action) == ["type", "orders", "grouping", "builder"]
    assert list(o.action["orders"][0]) == ["a", "b", "p", "s", "r", "t"]
    assert o.connection_id == _reference_hash(o.action, NONCE, None, None)
    assert o.typed_data["message"] == {"source": "a", "connectionId": o.connection_id}
    assert o.typed_data["domain"] == {"name": "Exchange", "version": "1", "chainId": 1337, "verifyingContract": "0x" + "00" * 20}
    assert o.exchange_url == HYPERLIQUID_EXCHANGE_URL
    assert hyperliquid_outcome_asset(96, 1) == 100_000_961 and hyperliquid_outcome_asset(1, 0) == 100_000_010


def test_no_builder_by_default() -> None:
    """Without the developer's builder the order carries none: no default."""
    o = hyperliquid_order(outcome=96, side=1, is_buy=True, price="0.45", size="1", nonce=NONCE)
    assert "builder" not in o.action
    for kw in ({"builder": BUILDER}, {"builder_fee": 10}):
        with pytest.raises(RouteError, match="both, or neither"):
            hyperliquid_order(outcome=96, side=1, is_buy=True, price="0.45", size="1", **kw)


def test_signature_recovers_and_post_body() -> None:
    """A key made in the test signs typed_data; the signature recovers to it,
    and post_body is the body the official SDK posts."""
    account = Account.create()
    for case, (kw, _, _) in PINNED.items():
        o = hyperliquid_order(**kw)
        signed = account.sign_message(encode_typed_data(full_message=o.typed_data))
        assert Account.recover_message(encode_typed_data(full_message=o.typed_data), signature=signed.signature) == account.address, case
        body = o.post_body("0x" + signed.signature.hex().removeprefix("0x"))
        assert body == {
            "action": o.action,
            "nonce": kw["nonce"],
            "signature": {"r": hex(signed.r), "s": hex(signed.s), "v": signed.v},
            "vaultAddress": kw.get("vault_address", None) and kw["vault_address"].lower(),
            "expiresAfter": kw.get("expires_after"),
        }, case
    raw = bytearray(signed.signature)
    raw[64] -= 27  # a signer that gives v as 0 or 1
    assert o.post_body("0x" + raw.hex())["signature"]["v"] == signed.v
    for bad in ("0x12", "0x" + "00" * 64 + "05", 123):
        with pytest.raises(RouteError, match="signature"):
            o.post_body(bad)  # type: ignore[arg-type]


def test_pinned_digests() -> None:
    """The bytes the TypeScript SDK's tests pin too: cloid lowercased, the
    vault and expiresAfter in the hash, testnet's source and URL."""
    for case, (kw, connection, digest) in PINNED.items():
        o = hyperliquid_order(**kw)
        assert o.connection_id == connection, case
        assert o.connection_id == _reference_hash(o.action, kw["nonce"], kw.get("vault_address", None) and kw["vault_address"].lower(), kw.get("expires_after")), case
        assert _digest(o.typed_data) == digest, case
        assert o.digest == digest, case
    o = hyperliquid_order(**PINNED["cloid_vault_expires_testnet"][0])
    assert o.action["orders"][0]["c"] == "0x000000000000000000000000000000ff"
    assert o.typed_data["message"]["source"] == "b" and o.exchange_url == HYPERLIQUID_TESTNET_EXCHANGE_URL
    assert o.vault_address == "0x1719884eb866cb12b2287399b15f7db5e7d775ea" and o.expires_after == 1794650060000


@pytest.mark.parametrize(
    ("kw", "match"),
    [
        ({"outcome": -1}, "outcome"),
        ({"outcome": "96"}, "outcome"),
        ({"outcome": 2**53}, "too large"),
        ({"side": 2}, "side"),
        ({"side": True}, "side"),
        ({"is_buy": "yes"}, "is_buy"),
        ({"tif": "GTC"}, "tif"),
        ({"reduce_only": 1}, "reduce_only"),
        ({"price": 0.5}, "float"),
        ({"price": "0"}, "above 0"),
        ({"price": "0.123456"}, "5 significant"),
        ({"price": "0.000012345"}, "8 decimals"),
        ({"price": "0.00123", "sz_decimals": 6}, "2 decimals"),
        ({"size": "-1"}, "above 0"),
        ({"size": "1.5", "sz_decimals": 0}, "0 decimals"),
        ({"size": "0.000000001"}, "8 decimals"),
        ({"size": "1.0000000000000000000000000000001"}, "8 decimals"),
        ({"price": "0.50000000000000000000000000000001"}, "5 significant"),
        ({"sz_decimals": 9}, "sz_decimals"),
        ({"cloid": "0x01"}, "cloid"),
        ({"builder": "0xabc", "builder_fee": 1}, "builder"),
        ({"builder": BUILDER, "builder_fee": 1001}, "builder_fee"),
        ({"builder": BUILDER, "builder_fee": -1}, "builder_fee"),
        ({"builder": BUILDER, "builder_fee": True}, "builder_fee"),
        ({"nonce": 0}, "nonce"),
        ({"nonce": 2**64}, "nonce"),
        ({"vault_address": "vault"}, "vault_address"),
        ({"expires_after": 0}, "expires_after"),
        ({"mainnet": "yes"}, "mainnet"),
    ],
)
def test_refusals(kw: dict, match: str) -> None:
    base = dict(outcome=96, side=0, is_buy=True, price="0.5", size="1", nonce=NONCE)
    with pytest.raises(RouteError, match=match):
        hyperliquid_order(**(base | kw))


def test_prices_and_sizes() -> None:
    """5 significant figures, an integer price always, 8 - szDecimals price
    decimals and szDecimals size decimals when the developer gives szDecimals;
    the wire has no trailing zeros."""
    order = lambda **kw: hyperliquid_order(**(dict(outcome=1, side=0, is_buy=True, price="0.5", size="1", nonce=NONCE) | kw)).action["orders"][0]
    assert order(price="0.12345")["p"] == "0.12345"
    assert order(price="123456")["p"] == "123456", "an integer price always passes"
    assert order(price="0.50000")["p"] == "0.5"
    assert order(price="0.0001234", sz_decimals=1)["p"] == "0.0001234"
    assert order(size="1.25", sz_decimals=2)["s"] == "1.25"
    assert order(size="100")["s"] == "100"
    assert order(size="1E+2")["s"] == "100"
    assert order(size="123456789012345678901234567890")["s"] == "123456789012345678901234567890", "exact past 28 digits"
    with pytest.raises(RouteError):
        order(price="0.0001234", sz_decimals=2)


def test_default_nonce_is_now() -> None:
    before = int(time.time() * 1000)
    o = hyperliquid_order(outcome=1, side=0, is_buy=True, price="0.5", size="1")
    assert before <= o.nonce <= int(time.time() * 1000)


def test_approve_builder_fee() -> None:
    """The user's main wallet approves the developer's builder: the typed
    data signing.py builds (HyperliquidTransaction:ApproveBuilderFee on the
    wallet's chain), recoverable, and its body."""
    a = hyperliquid_approve_builder_fee(builder=BUILDER, max_fee_rate="0.01%", signature_chain_id=42161, nonce=NONCE + 3)
    assert a.action == {
        "type": "approveBuilderFee", "hyperliquidChain": "Mainnet", "signatureChainId": "0xa4b1",
        "maxFeeRate": "0.01%", "builder": BUILDER, "nonce": NONCE + 3,
    }
    assert a.typed_data["domain"] == {"name": "HyperliquidSignTransaction", "version": "1", "chainId": 42161, "verifyingContract": "0x" + "00" * 20}
    assert a.typed_data["types"]["HyperliquidTransaction:ApproveBuilderFee"] == [
        {"name": "hyperliquidChain", "type": "string"},
        {"name": "maxFeeRate", "type": "string"},
        {"name": "builder", "type": "address"},
        {"name": "nonce", "type": "uint64"},
    ]
    assert _digest(a.typed_data) == APPROVE_DIGEST
    assert a.digest == APPROVE_DIGEST
    account = Account.create()
    signed = account.sign_message(encode_typed_data(full_message=a.typed_data))
    assert Account.recover_message(encode_typed_data(full_message=a.typed_data), signature=signed.signature) == account.address
    body = a.post_body("0x" + signed.signature.hex().removeprefix("0x"))
    assert body["vaultAddress"] is None and body["expiresAfter"] is None and body["action"] == a.action
    t = hyperliquid_approve_builder_fee(builder=BUILDER, max_fee_rate="1%", signature_chain_id=421614, mainnet=False, nonce=1)
    assert t.action["hyperliquidChain"] == "Testnet" and t.action["signatureChainId"] == "0x66eee" and t.exchange_url == HYPERLIQUID_TESTNET_EXCHANGE_URL
    for kw, match in (
        ({"max_fee_rate": "0.01"}, "max_fee_rate"),
        ({"max_fee_rate": "1.5%"}, "at most 1%"),
        ({"max_fee_rate": "1.00000000000000001%"}, "at most 1%"),
        ({"signature_chain_id": 0}, "signature_chain_id"),
        ({"builder": "0x12"}, "builder"),
        ({"mainnet": 1}, "mainnet"),
    ):
        with pytest.raises(RouteError, match=match):
            hyperliquid_approve_builder_fee(**(dict(builder=BUILDER, max_fee_rate="0.01%", signature_chain_id=42161, nonce=1) | kw))
    assert hyperliquid_approve_builder_fee(builder=BUILDER, max_fee_rate="1.000%", signature_chain_id=42161, nonce=1).action["maxFeeRate"] == "1.000%"


def test_exports() -> None:
    assert skewtape.hyperliquid_approve_builder_fee is hyperliquid_approve_builder_fee
    assert isinstance(skewtape.route("hyperliquid", outcome=1, side=0, is_buy=True, price="0.5", size="1"), skewtape.HyperliquidOrder)
