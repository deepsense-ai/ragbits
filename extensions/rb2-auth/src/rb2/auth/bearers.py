"""The opaque bearers this package issues itself — service account keys (ADR 0266) and the OAuth
authorization server's tokens (ADR 0267) — and the rules every one of them shares.

A bearer is ``<prefix><id>_<secret>``: the prefix says which kind it is before anything is looked up
(so the identity chain can hand it to the one provider that owns it, and a secret scanner can find one
pasted where it should not be), the id is the row's key, and the secret is 256 random bits stored only
as a SHA-256 digest and compared in constant time. A fast digest is right here and wrong for a
password: there is nothing to guess.

Every bearer names the **resource** it was issued for — an MCP channel's URL — and is accepted only on
a request under that resource's path (:func:`under_resource`). A key for one channel therefore opens
no other route of the project, which is RFC 8707's audience restriction applied where the request
lands rather than trusted to the client.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from rb2.ext.config import base_url
from rb2.ext.identity import SERVICE_ACCOUNT_KEY_PREFIX

from .tables import OAUTH_CODES, OAUTH_REQUESTS, OAUTH_TOKENS, SERVICE_ACCOUNT_KEYS, now_utc

if TYPE_CHECKING:
    from rb2.db import WriteView

#: The prefixes of what this package issues. Service account keys take core's, which a channel shows.
ACCESS_TOKEN_PREFIX = "ragbits_at_"
REFRESH_TOKEN_PREFIX = "ragbits_rt_"
#: An authorization code: never a bearer, but parsed and stored the same way.
CODE_PREFIX = "ragbits_ac_"
KEY_PREFIX = SERVICE_ACCOUNT_KEY_PREFIX
#: Every prefix a bearer of ours starts with — what the embed-token provider leaves alone.
OWN_PREFIXES = (ACCESS_TOKEN_PREFIX, REFRESH_TOKEN_PREFIX, KEY_PREFIX)

_ID_BYTES = 8
_SECRET_BYTES = 32


def new_id() -> str:
    """A row id for a bearer: hex, so it never contains the ``_`` the bearer is split on."""
    return secrets.token_hex(_ID_BYTES)


def mint(prefix: str, row_id: str | None = None) -> tuple[str, str, str]:
    """A fresh bearer of ``prefix``: ``(row_id, bearer, digest)`` — the bearer is handed out once and
    only the digest is kept."""
    row_id = row_id or new_id()
    secret = secrets.token_urlsafe(_SECRET_BYTES)
    return row_id, f"{prefix}{row_id}_{secret}", digest(secret)


def digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def parse(bearer: str, prefix: str) -> tuple[str, str] | None:
    """``(row_id, secret)`` of a bearer of ``prefix``, or ``None`` when it is not well-formed."""
    if not bearer.startswith(prefix):
        return None
    row_id, sep, secret = bearer[len(prefix) :].partition("_")
    if not sep or not secret or len(row_id) != _ID_BYTES * 2 or not all(c in "0123456789abcdef" for c in row_id):
        return None
    return row_id, secret


def matches(secret: str, stored_digest: object) -> bool:
    """Whether ``secret`` is the one ``stored_digest`` was made from, in constant time."""
    return isinstance(stored_digest, str) and hmac.compare_digest(digest(secret), stored_digest)


def display_prefix(bearer: str) -> str:
    """What a list shows of a bearer: its kind and the first characters of its id."""
    for prefix in OWN_PREFIXES:
        if bearer.startswith(prefix):
            return f"{bearer[: len(prefix) + 6]}…"
    return "…"


# --- resources -----------------------------------------------------------------------------------


def canonical_resource(resource: str) -> str | None:
    """``resource`` as this server names it (RFC 8707): an absolute URL on this server's own origin,
    no fragment, no query, no trailing slash — or ``None`` when it is not one of ours. A token for
    another origin is not this server's to issue."""
    parsed = urlparse(resource.strip())
    own = urlparse(base_url())
    if parsed.scheme not in ("http", "https") or parsed.fragment or parsed.query:
        return None
    if (parsed.scheme, parsed.netloc.lower()) != (own.scheme, own.netloc.lower()):
        return None
    path = parsed.path.rstrip("/")
    return f"{own.scheme}://{own.netloc}{path}"


def resource_path(resource: str) -> str:
    return urlparse(resource).path.rstrip("/")


def under_resource(request_path: str, resource: str) -> bool:
    """Whether a request at ``request_path`` is within ``resource`` — the path itself or below it,
    on a segment boundary, so ``/mcp`` never admits ``/mcp-admin``."""
    path = resource_path(resource)
    if not path:
        return True
    return request_path == path or request_path.startswith(f"{path}/")


# --- what an account leaves behind ----------------------------------------------------------------


def forget_accounts_in(txn: WriteView, user_ids: set[str]) -> dict[str, int]:
    """Every bearer naming one of ``user_ids`` — the keys and tokens an account deletion or a tenant
    erasure must not leave able to resolve. Codes and pending requests go too: a code redeemed after
    its account is gone would mint a token for nobody."""
    removed: dict[str, int] = {}
    for table in (SERVICE_ACCOUNT_KEYS, OAUTH_TOKENS, OAUTH_CODES, OAUTH_REQUESTS):
        doomed = [key for key, row in txn.prefix(table) if row.get("user_id") in user_ids]
        removed[table.name] = sum(txn.delete(table, key) for key in doomed)
    return removed


def sweep_expired_in(txn: WriteView, now: datetime | None = None) -> int:
    """Remove every expired request, code and token. Keys do not expire; a revoked one is gone."""
    now = now or now_utc()
    swept = 0
    for table in (OAUTH_REQUESTS, OAUTH_CODES, OAUTH_TOKENS):
        doomed = [key for key, row in txn.prefix(table) if _expired(row, now)]
        swept += sum(txn.delete(table, key) for key in doomed)
    return swept


def _expired(row: dict[str, Any], now: datetime) -> bool:
    expires = row.get("expires_at")
    return isinstance(expires, datetime) and expires <= now
