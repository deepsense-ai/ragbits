"""Connections-owned configuration.

The Google client id/secret are read from the same environment variables the auth extension reads
(``GOOGLE_CLIENT_ID``/``GOOGLE_CLIENT_SECRET``) but are declared here rather than imported from it:
connections uses them to mint *connection grants*, which is its own concern, and borrowing auth's
accessor was what made this package depend on a sign-in provider it never calls (undone by the identity seam, ADR 0039).
"""

from __future__ import annotations

import os

from rb2.adapters.pydantic import build_context, build_tools


def connection_encryption_key() -> bytes | None:
    """The ``Fernet`` key (``Fernet.generate_key()``-shaped) that encrypts connection grants'
    ``credential_data`` at rest (see ``store.py``). ``None`` — unset, or the ``.env.example``
    placeholder — means grants are stored in plaintext; ``ConnectionGrantStore`` logs a loud
    warning once when that happens rather than refusing to run, so an existing dev setup that
    hasn't set this yet keeps working unchanged."""
    load_env()
    value = configured(os.getenv("RAGBITS_CONNECTION_ENCRYPTION_KEY"))
    return value.encode("ascii") if value else None


def google_client_id() -> str | None:
    """The Google OAuth2 client connection grants are minted against (``GOOGLE_CLIENT_ID``)."""
    load_env()
    return configured(os.getenv("GOOGLE_CLIENT_ID"))


def google_client_secret() -> str | None:
    load_env()
    return configured(os.getenv("GOOGLE_CLIENT_SECRET"))
