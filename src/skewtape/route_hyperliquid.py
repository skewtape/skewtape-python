"""sk.route for Hyperliquid's HIP-4 outcome markets (E21-T3): an unsigned
order, with the developer's own builder code, for the developer to sign.

An order is an L1 action: its MessagePack bytes, the nonce, the vault flag
and expiresAfter are hashed with Keccak-256, and the hash is signed as a
"phantom agent" under the EIP-712 domain "Exchange" on chain 1337 (the
signing page and the official Python SDK's signing.py, read 14 Nov 2026).
A wallet that only signs for its own chain will not sign chain 1337: L1
actions are signed by a key the developer holds, usually an API wallet the
user approved. Nothing here signs, sends or takes a key.

A builder code is the developer's: {"b": address, "f": fee in tenths of a
basis point}. The user approves a maximum fee for that builder first, with
their main wallet (approve_builder_fee builds that request, unsigned). With
no builder, the order carries none: no default code exists here.

    order = skewtape.route(
        venue="hyperliquid", outcome=96, side=0, is_buy=False,
        price="0.55", size="20", builder="0xYourBuilder", builder_fee=10,
    )
    signature = your_api_wallet.sign_typed_data(order.typed_data)
    body = order.post_body(signature)  # POST to HYPERLIQUID_EXCHANGE_URL

Fees, read 14 Nov 2026. The HIP-4 page: "Fees are currently zero for outcome
markets for initial testing. However, builder codes do work the same as
normal spot trading, where builders earn builder fees on sell orders that
specify their builder code." The fees page: "Outcome trading only charges
fees when closing or settling, not when opening outcome positions." The two
do not agree, and the testnet-only deployer page says builder fees also
apply to buy orders, best effort; the order is the same either way.
"""

from __future__ import annotations

import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from ._keccak import keccak256
from ._msgpack import packb
from .route import MAX_SAFE_INTEGER, RouteError, _address, _decimal

# Endpoints the developer posts to ("Exchange endpoint"). route never calls them.
HYPERLIQUID_EXCHANGE_URL = "https://api.hyperliquid.xyz/exchange"
HYPERLIQUID_TESTNET_EXCHANGE_URL = "https://api.hyperliquid-testnet.xyz/exchange"

# "Outcome asset ID: 100_000_000 + encoding", encoding = 10 * outcome + side,
# "Only side 0 and side 1 are valid" (api/asset-ids).
HYPERLIQUID_OUTCOME_ASSET_BASE = 100_000_000

# The L1 action's EIP-712 domain and type (signing.py, l1_payload).
HYPERLIQUID_L1_DOMAIN: dict[str, Any] = {
    "name": "Exchange",
    "version": "1",
    "chainId": 1337,
    "verifyingContract": "0x0000000000000000000000000000000000000000",
}
HYPERLIQUID_AGENT_TYPE = [
    {"name": "source", "type": "string"},
    {"name": "connectionId", "type": "bytes32"},
]

# Time in force ("Place an order"): "Alo" adds liquidity only, "Ioc" takes
# what crosses now (a market order is an Ioc at the worst price accepted).
HYPERLIQUID_TIFS = ("Gtc", "Ioc", "Alo")

# "Prices can have up to 5 significant figures, but no more than
# MAX_DECIMALS - szDecimals decimal places where MAX_DECIMALS is 6 for perps
# and 8 for spot" (api/tick-and-lot-size). Outcomes trade like spot ("The
# outcome trading API is similar to spot", the HIP-4 page), so 8.
HYPERLIQUID_PRICE_SIG_FIGS = 5
HYPERLIQUID_SPOT_MAX_DECIMALS = 8

# "Builder fees charged can be at most 0.1% on perps and 1% on spot"
# (trading/builder-codes); f is "in tenths of basis points", so spot's 1% is
# 1000. The docs name no cap for outcomes; they inherit spot's behaviour.
HYPERLIQUID_BUILDER_FEE_MAX = 1000

# A user-signed action's EIP-712 domain (signing.py, sign_user_signed_action).
# signatureChainId is the chain the signing wallet is on: the docs' example is
# "0xa4b1" (Arbitrum One); the official SDK sends "0x66eee".
HYPERLIQUID_SIGN_DOMAIN_NAME = "HyperliquidSignTransaction"
HYPERLIQUID_APPROVE_BUILDER_FEE_TYPE = [
    {"name": "hyperliquidChain", "type": "string"},
    {"name": "maxFeeRate", "type": "string"},
    {"name": "builder", "type": "address"},
    {"name": "nonce", "type": "uint64"},
]

_SIGNATURE = re.compile(r"^0x[0-9a-fA-F]{130}$")
_CLOID = re.compile(r"^0x[0-9a-fA-F]{32}$")
_EIP712_DOMAIN_TYPE = [
    {"name": "name", "type": "string"},
    {"name": "version", "type": "string"},
    {"name": "chainId", "type": "uint256"},
    {"name": "verifyingContract", "type": "address"},
]


def _encode_field(kind: str, value: Any) -> bytes:
    if kind == "string":
        return keccak256(str(value).encode("utf-8"))
    if kind == "bytes32":
        return bytes.fromhex(str(value)[2:])
    if kind == "address":
        return int(str(value), 16).to_bytes(32, "big")
    if re.fullmatch(r"uint\d+", kind):
        return int(value).to_bytes(32, "big")
    raise RouteError(f"EIP-712: type {kind} is not one this package hashes")


def _hash_struct(name: str, fields: list[dict[str, str]], value: Mapping[str, Any]) -> bytes:
    type_hash = keccak256(f"{name}({','.join(f['type'] + ' ' + f['name'] for f in fields)})".encode())
    return keccak256(type_hash + b"".join(_encode_field(f["type"], value[f["name"]]) for f in fields))


def eip712_digest(typed: Mapping[str, Any]) -> str:
    """The EIP-712 digest of flat typed data (strings, addresses, unsigned
    integers, bytes32): what a signer that signs a hash signs. Some libraries
    refuse the type name "HyperliquidTransaction:ApproveBuilderFee" (viem: a
    colon); its digest is the same."""
    primary = typed["primaryType"]
    domain = _hash_struct("EIP712Domain", _EIP712_DOMAIN_TYPE, typed["domain"])
    return "0x" + keccak256(b"\x19\x01" + domain + _hash_struct(primary, typed["types"][primary], typed["message"])).hex()


def hyperliquid_outcome_asset(outcome: int, side: int) -> int:
    """The order's asset id for side (0 or 1) of outcome: 100_000_000 +
    10 * outcome + side. Coin "#960" is outcome 96, side 0."""
    if isinstance(outcome, bool) or not isinstance(outcome, int) or outcome < 0:
        raise RouteError(f"outcome: a non-negative integer, not {outcome!r}")
    if side not in (0, 1) or isinstance(side, bool):
        raise RouteError(f"side: 0 or 1 (the outcome's two sides), not {side!r}")
    asset = HYPERLIQUID_OUTCOME_ASSET_BASE + 10 * outcome + side
    if asset > MAX_SAFE_INTEGER:  # as TypeScript bounds it: the SDKs refuse the same orders
        raise RouteError("outcome: too large")
    return asset


def _wire(name: str, value: Decimal | str | int) -> tuple[Decimal, str]:
    """A positive number as the venue's wire string: no trailing zeros ("if
    implementing signing, trailing zeroes should be removed"), no exponent.
    Exact: Decimal.normalize() would round a number past 28 digits, so a size
    of "1.000...0001" would be sent as "1"."""
    d = _decimal(name, value)
    if d <= 0:
        raise RouteError(f"{name}: must be above 0, not {value!r}")
    text = f"{d:f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return d, text


def _decimals(wire: str) -> int:
    return len(wire.partition(".")[2])


def _significant(wire: str) -> int:
    """The significant figures of a wire with decimals (an integer price has
    no limit): its digits less the leading zeros."""
    return len(wire.replace(".", "").lstrip("0"))


@dataclass(frozen=True)
class HyperliquidOrder:
    """An unsigned Hyperliquid order: the action, its nonce and the EIP-712
    typed data the developer's key signs (typed_data), then post_body."""

    action: dict[str, Any]
    nonce: int
    connection_id: str
    typed_data: dict[str, Any]
    vault_address: str | None
    expires_after: int | None
    exchange_url: str

    @property
    def digest(self) -> str:
        """The EIP-712 digest of typed_data, for a signer that signs a hash."""
        return eip712_digest(self.typed_data)

    def post_body(self, signature: str) -> dict[str, Any]:
        """The POST /exchange body for signature, the 65-byte 0x-prefixed
        signature of typed_data ("action", "nonce", "signature",
        "vaultAddress", "expiresAfter", as the official SDK sends them)."""
        return _post_body(self.action, self.nonce, signature, self.vault_address, self.expires_after)


@dataclass(frozen=True)
class HyperliquidApproveBuilderFee:
    """An unsigned approveBuilderFee: the user's main wallet signs typed_data
    once per builder before orders carry that builder's code."""

    action: dict[str, Any]
    nonce: int
    typed_data: dict[str, Any]
    exchange_url: str

    @property
    def digest(self) -> str:
        """The EIP-712 digest of typed_data: a browser wallet signs typed_data
        (eth_signTypedData_v4), a library that refuses its type name signs
        this."""
        return eip712_digest(self.typed_data)

    def post_body(self, signature: str) -> dict[str, Any]:
        """The POST /exchange body for the main wallet's signature of
        typed_data. A user-signed action takes no vault and no expiresAfter."""
        return _post_body(self.action, self.nonce, signature, None, None)


def _split_signature(signature: str) -> dict[str, Any]:
    if not isinstance(signature, str) or not _SIGNATURE.match(signature):
        raise RouteError("signature: the 65-byte 0x-prefixed signature (r, s, v) of typed_data")
    raw = bytes.fromhex(signature[2:])
    v = raw[64]
    if v < 27:
        v += 27
    if v not in (27, 28):
        raise RouteError(f"signature: v is {raw[64]}, not 27 or 28 (or 0 or 1)")
    # As the official SDK sends it: r and s as 0x hex, v as a number.
    return {"r": hex(int.from_bytes(raw[:32], "big")), "s": hex(int.from_bytes(raw[32:64], "big")), "v": v}


def _post_body(action: dict[str, Any], nonce: int, signature: str, vault: str | None, expires: int | None) -> dict[str, Any]:
    return {
        "action": action,
        "nonce": nonce,
        "signature": _split_signature(signature),
        "vaultAddress": vault,
        "expiresAfter": expires,
    }


def _nonce(nonce: int | None) -> int:
    if nonce is None:
        return int(time.time() * 1000)
    if isinstance(nonce, bool) or not isinstance(nonce, int) or nonce <= 0 or nonce >= 1 << 64:
        raise RouteError(f"nonce: milliseconds since the epoch, a positive 64-bit integer, not {nonce!r}")
    return nonce


def hyperliquid_action_hash(action: Mapping[str, Any], nonce: int, vault_address: str | None = None, expires_after: int | None = None) -> bytes:
    """Keccak-256 of the action's MessagePack bytes, the nonce (8 bytes, big
    endian), the vault flag (0x00, or 0x01 and the vault's 20 bytes) and, when
    set, 0x00 and expiresAfter (8 bytes): signing.py's action_hash."""
    data = packb(action) + nonce.to_bytes(8, "big")
    if vault_address is None:
        data += b"\x00"
    else:
        data += b"\x01" + bytes.fromhex(vault_address[2:])
    if expires_after is not None:
        data += b"\x00" + expires_after.to_bytes(8, "big")
    return keccak256(data)


def hyperliquid_l1_typed_data(connection_id: bytes, *, mainnet: bool = True) -> dict[str, Any]:
    """The EIP-712 typed data of an L1 action's phantom agent: source "a" on
    mainnet, "b" on testnet, and the action hash as connectionId."""
    return {
        "types": {"EIP712Domain": _EIP712_DOMAIN_TYPE, "Agent": HYPERLIQUID_AGENT_TYPE},
        "primaryType": "Agent",
        "domain": dict(HYPERLIQUID_L1_DOMAIN),
        "message": {"source": "a" if mainnet else "b", "connectionId": "0x" + connection_id.hex()},
    }


def hyperliquid_order(
    *,
    outcome: int,
    side: int,
    is_buy: bool,
    price: Decimal | str | int,
    size: Decimal | str | int,
    tif: str = "Gtc",
    reduce_only: bool = False,
    cloid: str | None = None,
    builder: str | None = None,
    builder_fee: int | None = None,
    sz_decimals: int | None = None,
    nonce: int | None = None,
    vault_address: str | None = None,
    expires_after: int | None = None,
    mainnet: bool = True,
) -> HyperliquidOrder:
    """An unsigned order on side (0 or 1) of HIP-4 outcome `outcome`.

    is_buy buys that side's token, else sells it. price and size are
    decimals (str or Decimal, never float): the price has at most 5
    significant figures (an integer price always passes) and at most
    8 - sz_decimals decimals, the size at most sz_decimals decimals. The docs
    do not give an outcome's szDecimals; pass it to check the order here,
    else only the 5 figures and 8 decimals are checked and the venue rejects
    the rest. builder and builder_fee (tenths of a basis point, at most 1000)
    are the developer's own and go together; with neither, the order carries
    no builder. nonce defaults to now in milliseconds; vault_address trades
    for a vault or subaccount; expires_after (milliseconds) makes the venue
    drop the action after it.
    """
    asset = hyperliquid_outcome_asset(outcome, side)
    if not isinstance(is_buy, bool):
        raise RouteError("is_buy: True to buy the side's token, False to sell it")
    if not isinstance(reduce_only, bool):
        raise RouteError("reduce_only: True or False")
    if tif not in HYPERLIQUID_TIFS:
        raise RouteError(f"tif: one of {', '.join(HYPERLIQUID_TIFS)}")
    if sz_decimals is not None and (isinstance(sz_decimals, bool) or not isinstance(sz_decimals, int) or not 0 <= sz_decimals <= HYPERLIQUID_SPOT_MAX_DECIMALS):
        raise RouteError(f"sz_decimals: an integer from 0 to {HYPERLIQUID_SPOT_MAX_DECIMALS}")
    max_price_decimals = HYPERLIQUID_SPOT_MAX_DECIMALS - (sz_decimals or 0)
    max_size_decimals = HYPERLIQUID_SPOT_MAX_DECIMALS if sz_decimals is None else sz_decimals
    p, price_wire = _wire("price", price)
    if p != p.to_integral_value():
        if _significant(price_wire) > HYPERLIQUID_PRICE_SIG_FIGS:
            raise RouteError(f"price: at most {HYPERLIQUID_PRICE_SIG_FIGS} significant figures, not {price_wire}")
        if _decimals(price_wire) > max_price_decimals:
            raise RouteError(f"price: at most {max_price_decimals} decimals, not {price_wire}")
    _, size_wire = _wire("size", size)
    if _decimals(size_wire) > max_size_decimals:
        raise RouteError(f"size: at most {max_size_decimals} decimals, not {size_wire}")
    wire: dict[str, Any] = {"a": asset, "b": is_buy, "p": price_wire, "s": size_wire, "r": reduce_only, "t": {"limit": {"tif": tif}}}
    if cloid is not None:
        if not isinstance(cloid, str) or not _CLOID.match(cloid):
            raise RouteError("cloid: a 0x-prefixed 128-bit hex string")
        wire["c"] = cloid.lower()
    action: dict[str, Any] = {"type": "order", "orders": [wire], "grouping": "na"}
    if (builder is None) != (builder_fee is None):
        raise RouteError("builder and builder_fee: both, or neither (no default builder exists)")
    if builder is not None:
        address = _address("builder", builder).lower()
        if isinstance(builder_fee, bool) or not isinstance(builder_fee, int) or not 0 <= builder_fee <= HYPERLIQUID_BUILDER_FEE_MAX:
            raise RouteError(f"builder_fee: tenths of a basis point, an integer from 0 to {HYPERLIQUID_BUILDER_FEE_MAX} (1%, spot's cap)")
        action["builder"] = {"b": address, "f": builder_fee}
    n = _nonce(nonce)
    vault = None if vault_address is None else _address("vault_address", vault_address).lower()
    if expires_after is not None and (isinstance(expires_after, bool) or not isinstance(expires_after, int) or not 0 < expires_after < 1 << 64):
        raise RouteError("expires_after: milliseconds since the epoch, a positive 64-bit integer")
    if not isinstance(mainnet, bool):
        raise RouteError("mainnet: True or False")
    connection = hyperliquid_action_hash(action, n, vault, expires_after)
    return HyperliquidOrder(
        action=action,
        nonce=n,
        connection_id="0x" + connection.hex(),
        typed_data=hyperliquid_l1_typed_data(connection, mainnet=mainnet),
        vault_address=vault,
        expires_after=expires_after,
        exchange_url=HYPERLIQUID_EXCHANGE_URL if mainnet else HYPERLIQUID_TESTNET_EXCHANGE_URL,
    )


def hyperliquid_approve_builder_fee(
    *,
    builder: str,
    max_fee_rate: str,
    signature_chain_id: int,
    nonce: int | None = None,
    mainnet: bool = True,
) -> HyperliquidApproveBuilderFee:
    """The unsigned approveBuilderFee the user's main wallet signs once
    before orders carry builder's code: max_fee_rate is a percent string
    ("0.001%" is f=1, the official SDK's example; at most "1%"), and
    signature_chain_id the chain the wallet signs on (42161, 0xa4b1, for
    Arbitrum One, the docs' example)."""
    address = _address("builder", builder).lower()
    if not isinstance(max_fee_rate, str) or not re.fullmatch(r"\d+(\.\d+)?%", max_fee_rate):
        raise RouteError('max_fee_rate: a percent string such as "0.01%"')
    if Decimal(max_fee_rate[:-1]) > 1:
        raise RouteError("max_fee_rate: at most 1% (spot's cap; outcomes inherit it)")
    if isinstance(signature_chain_id, bool) or not isinstance(signature_chain_id, int) or signature_chain_id <= 0:
        raise RouteError("signature_chain_id: the chain id the signing wallet is on, a positive integer")
    if not isinstance(mainnet, bool):
        raise RouteError("mainnet: True or False")
    n = _nonce(nonce)
    chain = "Mainnet" if mainnet else "Testnet"
    action = {
        "type": "approveBuilderFee",
        "hyperliquidChain": chain,
        "signatureChainId": hex(signature_chain_id),
        "maxFeeRate": max_fee_rate,
        "builder": address,
        "nonce": n,
    }
    typed = {
        "types": {"EIP712Domain": _EIP712_DOMAIN_TYPE, "HyperliquidTransaction:ApproveBuilderFee": HYPERLIQUID_APPROVE_BUILDER_FEE_TYPE},
        "primaryType": "HyperliquidTransaction:ApproveBuilderFee",
        "domain": {
            "name": HYPERLIQUID_SIGN_DOMAIN_NAME,
            "version": "1",
            "chainId": signature_chain_id,
            "verifyingContract": "0x0000000000000000000000000000000000000000",
        },
        "message": {"hyperliquidChain": chain, "maxFeeRate": max_fee_rate, "builder": address, "nonce": n},
    }
    return HyperliquidApproveBuilderFee(
        action=action,
        nonce=n,
        typed_data=typed,
        exchange_url=HYPERLIQUID_EXCHANGE_URL if mainnet else HYPERLIQUID_TESTNET_EXCHANGE_URL,
    )


__all__ = [
    "HYPERLIQUID_EXCHANGE_URL",
    "HYPERLIQUID_OUTCOME_ASSET_BASE",
    "HYPERLIQUID_TESTNET_EXCHANGE_URL",
    "HyperliquidApproveBuilderFee",
    "HyperliquidOrder",
    "eip712_digest",
    "hyperliquid_action_hash",
    "hyperliquid_approve_builder_fee",
    "hyperliquid_l1_typed_data",
    "hyperliquid_order",
    "hyperliquid_outcome_asset",
]
