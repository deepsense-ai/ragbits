"""Value serialization: every table value is a msgpack map.

The one rule (the JSONB discipline carried over): a value is always a dict, readers tolerate
missing keys, and adding a key is always compatible. Binary payloads (blob data, journal
ciphertext) ride inside the map as msgpack ``bin`` — no base64 tax.
"""

from __future__ import annotations

from typing import Any, Protocol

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


class ValueCodec(Protocol):
    """Application-owned at-rest transformation, installed when a Database opens.

    Receives serialized msgpack, table name and packed key. Implementations may bind
    authenticated ciphertext to that row identity. Every value passes through this seam,
    including schema metadata, extension state, binary blobs and outbox envelopes.
    Keys remain ordered plaintext. No network I/O: called within short transactions.
    Decode errors propagate; the database never retries as plaintext. See ADR 0082.
    """

    def encode(self, table: str, key: bytes, value: bytes) -> bytes:
        """Transform a serialized value before it reaches the backend."""
        ...

    def decode(self, table: str, key: bytes, value: bytes) -> bytes:
        """Recover serialized msgpack, refusing invalid or unexpected values."""
        ...
