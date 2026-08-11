"""Order-preserving tuple → bytes key codec.

Every table key in a ragbits database is a tuple of ``str | bytes | int`` components encoded so
that ``pack_key(a) < pack_key(b)`` (bytewise) iff ``a < b`` (tuple order). That single property
is what replaces SQL: composite primary keys become tuple keys, ``ORDER BY`` becomes a range
scan, ``WHERE tenant=? AND conversation=?`` becomes :func:`prefix_range`.

Encoding per component: one type-tag byte, then
- ``int``: 8-byte big-endian of ``value + 2**63`` (order-preserving for signed 64-bit),
- ``str``: UTF-8, then the bytes encoding,
- ``bytes``: each ``0x00`` escaped to ``0x00 0xFF``, terminated by ``0x00 0x00`` — so a value
  that is a strict prefix of another sorts first, and the terminator can never be produced by
  the escape.

Tags order int < str < bytes; mixed-type positions are legal but no table in this repo uses
them.
"""

from __future__ import annotations

_TAG_INT = b"\x01"
_TAG_STR = b"\x02"
_TAG_BYTES = b"\x03"

_INT_OFFSET = 1 << 63
_INT_MAX = (1 << 63) - 1
_INT_MIN = -(1 << 63)

KeyPart = int | str | bytes


def pack_key(*parts: KeyPart) -> bytes:
    """Encode a tuple of components into one order-preserving key."""
    out = bytearray()
    for part in parts:
        if isinstance(part, bool):  # bool is an int subclass; refuse the ambiguity
            raise TypeError("bool is not a valid key component")
        if isinstance(part, int):
            if not _INT_MIN <= part <= _INT_MAX:
                raise ValueError(f"key int out of signed-64 range: {part}")
            out += _TAG_INT
            out += (part + _INT_OFFSET).to_bytes(8, "big")
        elif isinstance(part, str):
            out += _TAG_STR
            out += part.encode("utf-8").replace(b"\x00", b"\x00\xff")
            out += b"\x00\x00"
        elif isinstance(part, bytes):
            out += _TAG_BYTES
            out += part.replace(b"\x00", b"\x00\xff")
            out += b"\x00\x00"
        else:
            raise TypeError(f"unsupported key component type: {type(part).__name__}")
    return bytes(out)


def unpack_key(key: bytes) -> tuple[KeyPart, ...]:
    """Decode a packed key back into its component tuple."""
    parts: list[KeyPart] = []
    i, n = 0, len(key)
    while i < n:
        tag = key[i : i + 1]
        i += 1
        if tag == _TAG_INT:
            if i + 8 > n:
                raise ValueError("truncated int key component")
            parts.append(int.from_bytes(key[i : i + 8], "big") - _INT_OFFSET)
            i += 8
        elif tag in (_TAG_STR, _TAG_BYTES):
            buf = bytearray()
            while True:
                j = key.find(b"\x00", i)
                if j == -1 or j + 1 >= n + 1:
                    raise ValueError("unterminated string key component")
                buf += key[i:j]
                nxt = key[j + 1 : j + 2]
                i = j + 2
                if nxt == b"\xff":
                    buf += b"\x00"
                    continue
                if nxt == b"\x00":
                    break
                raise ValueError("invalid escape in key component")
            parts.append(bytes(buf).decode("utf-8") if tag == _TAG_STR else bytes(buf))
        else:
            raise ValueError(f"unknown key tag: {tag!r}")
    return tuple(parts)


def prefix_range(*parts: KeyPart) -> tuple[bytes, bytes]:
    """``(lo, hi)`` bounds (lo inclusive, hi exclusive) covering every key extending ``parts``."""
    lo = pack_key(*parts)
    hi = bytearray(lo)
    while hi and hi[-1] == 0xFF:
        del hi[-1]
    if not hi:
        raise ValueError("cannot build an upper bound for an all-0xFF prefix")
    hi[-1] += 1
    return lo, bytes(hi)
