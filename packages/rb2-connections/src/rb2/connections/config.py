"""Connections-owned configuration (moved in from ``rb2.auth.config`` with the extraction)."""

from __future__ import annotations

import os

from rb2.auth.config import _configured, load_env


def connection_encryption_key() -> bytes | None:
    """The ``Fernet`` key (``Fernet.generate_key()``-shaped) that encrypts connection grants'
    ``credential_data`` at rest (see ``store.py``). ``None`` — unset, or the ``.env.example``
    placeholder — means grants are stored in plaintext; ``ConnectionGrantStore`` logs a loud
    warning once when that happens rather than refusing to run, so an existing dev setup that
    hasn't set this yet keeps working unchanged."""
    load_env()
    value = _configured(os.getenv("RAGBITS_CONNECTION_ENCRYPTION_KEY"))
    return value.encode("ascii") if value else None
