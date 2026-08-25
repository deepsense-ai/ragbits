"""Value serialization: every table value is a msgpack map.

The one rule (the JSONB discipline carried over): a value is always a dict, readers tolerate
missing keys, and adding a key is always compatible. Binary payloads (blob data, journal
ciphertext) ride inside the map as msgpack ``bin`` — no base64 tax.
"""

from __future__ import annotations

from typing import Any

import msgpack


def dumps(value: dict[str, Any]) -> bytes:
    if not isinstance(value, dict):
        raise TypeError(f"table values must be dicts, got {type(value).__name__}")
    return msgpack.packb(value, use_bin_type=True, datetime=True)


def loads(data: bytes) -> dict[str, Any]:
    value = msgpack.unpackb(data, raw=False, timestamp=3)
    if not isinstance(value, dict):
        raise ValueError("corrupt table value: not a msgpack map")
    return value
