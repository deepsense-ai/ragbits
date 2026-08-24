"""Embed tokens — the host-mediated auth handoff for the embedded widget case.

The widget (``@ragbits/chat`` on a third-party page) can't run the OAuth2 redirect flow itself, so the
*host's own backend* (which has already authenticated its own user) calls ``POST /api/auth/embed-token``
server-to-server with a shared secret to mint one of these for that user, then hands the resulting
string to ``<ChatWidget token={...} />``. The widget sends it back as ``Authorization: Bearer <token>``
on every request; :class:`~rb2.auth.identity.EmbedTokenProvider` verifies it directly — no DB
lookup, no session state, so the widget stays stateless.

Deliberately not a full JWT library: a minimal, self-contained HMAC-signed payload (base64url JSON +
base64url HMAC-SHA256 signature, dot-separated) is all a short-lived, single-purpose token needs, and
it avoids a new dependency for one call site.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

from .types import Principal

_DEFAULT_TTL_SECONDS = 15 * 60


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def _sign(body: str, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    return _b64encode(digest)


def mint_embed_token(*, user_id: str, tenant_key: str, secret: str, ttl_seconds: int = _DEFAULT_TTL_SECONDS) -> str:
    """Mint a short-lived, signed token encoding ``{user_id, tenant_key, exp}``."""
    payload = {
        "user_id": user_id,
        "tenant_key": tenant_key,
        "exp": int(time.time()) + ttl_seconds,
    }
    body = _b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    return f"{body}.{_sign(body, secret)}"


def verify_embed_token(token: str, secret: str) -> Principal | None:
    """Verify signature + expiry; ``None`` on any failure (malformed, tampered, or expired)."""
    try:
        body, signature = token.split(".", 1)
    except ValueError:
        return None
    if not hmac.compare_digest(_sign(body, secret), signature):
        return None
    try:
        payload = json.loads(_b64decode(body))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("exp", 0) < time.time():
        return None
    user_id = payload.get("user_id")
    tenant_key = payload.get("tenant_key")
    if not isinstance(user_id, str) or not isinstance(tenant_key, str):
        return None
    return Principal(user_id=user_id, tenant_key=tenant_key)
