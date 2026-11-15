"""MessagePack, the subset an exchange action holds.

Hyperliquid hashes an action's MessagePack bytes (``msgpack.packb`` in its
Python SDK, so maps keep their keys' insertion order and strings use the
str8/16/32 formats), and a byte off is another hash and a refused
signature. This writes what an order action holds: maps with string keys,
lists, strings, integers, booleans and None, each in the smallest format,
as ``msgpack.packb`` does. Anything else is refused rather than guessed.
"""

from __future__ import annotations

import struct
from typing import Any


def packb(value: Any) -> bytes:
    """The MessagePack bytes of value."""
    out = bytearray()
    _pack(value, out)
    return bytes(out)


def _pack(v: Any, out: bytearray) -> None:
    if v is None:
        out.append(0xC0)
    elif v is True:
        out.append(0xC3)
    elif v is False:
        out.append(0xC2)
    elif isinstance(v, int):
        _pack_int(v, out)
    elif isinstance(v, str):
        b = v.encode("utf-8")
        n = len(b)
        if n < 32:
            out.append(0xA0 | n)
        elif n < 1 << 8:
            out += bytes((0xD9, n))
        elif n < 1 << 16:
            out += b"\xda" + struct.pack(">H", n)
        else:
            out += b"\xdb" + struct.pack(">I", n)
        out += b
    elif isinstance(v, (list, tuple)):
        n = len(v)
        if n < 16:
            out.append(0x90 | n)
        elif n < 1 << 16:
            out += b"\xdc" + struct.pack(">H", n)
        else:
            out += b"\xdd" + struct.pack(">I", n)
        for item in v:
            _pack(item, out)
    elif isinstance(v, dict):
        n = len(v)
        if n < 16:
            out.append(0x80 | n)
        elif n < 1 << 16:
            out += b"\xde" + struct.pack(">H", n)
        else:
            out += b"\xdf" + struct.pack(">I", n)
        for key, item in v.items():
            if not isinstance(key, str):
                raise TypeError(f"msgpack: a map key must be a string, not {type(key).__name__}")
            _pack(key, out)
            _pack(item, out)
    else:
        raise TypeError(f"msgpack: {type(v).__name__} is not written (an action holds maps, lists, strings, integers, booleans and None)")


def _pack_int(v: int, out: bytearray) -> None:
    if 0 <= v < 0x80:
        out.append(v)
    elif -32 <= v < 0:
        out.append(v & 0xFF)
    elif v >= 0:
        if v < 1 << 8:
            out += bytes((0xCC, v))
        elif v < 1 << 16:
            out += b"\xcd" + struct.pack(">H", v)
        elif v < 1 << 32:
            out += b"\xce" + struct.pack(">I", v)
        elif v < 1 << 64:
            out += b"\xcf" + struct.pack(">Q", v)
        else:
            raise OverflowError("msgpack: integer past 64 bits")
    elif v >= -(1 << 7):
        out += b"\xd0" + struct.pack(">b", v)
    elif v >= -(1 << 15):
        out += b"\xd1" + struct.pack(">h", v)
    elif v >= -(1 << 31):
        out += b"\xd2" + struct.pack(">i", v)
    elif v >= -(1 << 63):
        out += b"\xd3" + struct.pack(">q", v)
    else:
        raise OverflowError("msgpack: integer past 64 bits")
