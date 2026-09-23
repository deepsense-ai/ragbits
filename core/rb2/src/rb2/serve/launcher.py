"""Verifying a launcher call — what a project checks instead of trusting its surroundings.

This is the *other* identity: who a call is **from**, not who it is **for**. A launcher proving
itself to a project it started shares nothing with the end user behind a browser session except
the word — no cookie, no tenant, no user row — so it sits beside :mod:`rb2.serve.identity` rather
than inside it. The minting end is `launcher/ragbits/src/identity.rs`; this is the verifying end, and
the two are pinned to each other by a published example token
(``contract/agent-image/v1/launcher-token.example.json``) that both sides test against.

It lives in core because the surfaces it guards are core's and its extensions' — the project user
directory, and the cross-tenant analytics read model (``rb2.analytics``). It used to live in
``rb2.auth``, which meant an extension needing nothing but :func:`launcher_only` had to depend
on the whole Google OAuth2 package (undone by the identity seam, ADR 0039).

A project exposes a few routes only its launcher may call — its user directory, and the cross-tenant
analytics read model. Authenticating those by where the call appears to come from does not survive an
execution provider (ADR 0026): off one machine there is no shared loopback to appeal to, and a
per-boot secret handed to every project the launcher starts authenticates "some project", never "the
launcher" — any of them can present it to any other.

So the launcher signs. It keeps an Ed25519 private key, hands each instance only the public half in
``RAGBITS_LAUNCHER_PUBLIC_KEY``, and mints one short-lived token per call, naming the instance it is
for and what it authorizes. This module is the verifying end, and deliberately the *only* thing that
authorizes such a call: ``RAGBITS_LAUNCHER`` says a launcher supervises this process, which any process
on the machine could equally say, so it decides nothing here.
"""

from __future__ import annotations

import base64
import json
import os
import time
from collections.abc import Callable
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import HTTPException, Request

#: Token version — and, prefixed onto the signed bytes, the domain separator that keeps a future
#: token format from being replayed as this one.
PREFIX = "ragbits1"

#: Where the token travels. Not ``Authorization``: that header is how a project resolves its *end
#: users* (:func:`rb2.serve.identity.get_principal`), and a launcher is not one of them.
HEADER = "x-ragbits-launcher-token"

PUBLIC_KEY_ENV = "RAGBITS_LAUNCHER_PUBLIC_KEY"
INSTANCE_ENV = "RAGBITS_INSTANCE_ID"

#: The project's user directory: read it, and amend who may use it.
SCOPE_ADMIN = "admin"

#: Tolerated clock difference between launcher and project. Both run in one environment — the same
#: machine, or pods whose nodes an NTP daemon keeps within milliseconds — so this covers skew, not
#: network travel.
LEEWAY_SECONDS = 5

#: The longest lifetime this verifier honours, whatever `exp` the launcher signed. The launcher
#: mints 60-second tokens; a launcher bug minting far longer ones must not quietly hand out an
#: effectively permanent bearer credential — the format is a cross-language contract now, and this
#: is the cheap place to bound it.
MAX_LIFETIME_SECONDS = 300

#: One message for every rejection. Which check failed tells an operator nothing the launcher's own
#: logs don't, and tells whoever is probing the route something.
_DENIED = "Launcher authentication required"


def _unpad(segment: str) -> bytes:
    """Decode one unpadded base64url segment of the token."""
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def _signed_claims(token: str, public_key: str) -> dict[str, Any] | None:
    """The token's claims if the launcher really signed them, else ``None``.

    The signature is checked before anything else is read: until it verifies, every byte in the
    token is whatever the caller chose to send.
    """
    signed, _, signature = token.rpartition(".")
    if not signed.startswith(f"{PREFIX}.") or not signature:
        return None
    try:
        Ed25519PublicKey.from_public_bytes(_unpad(public_key)).verify(_unpad(signature), signed.encode())
        claims = json.loads(_unpad(signed[len(PREFIX) + 1 :]))
    # binascii.Error, json.JSONDecodeError and a wrong-length key all derive from ValueError.
    except (InvalidSignature, ValueError):
        return None
    return claims if isinstance(claims, dict) else None


def launcher_only(scope: str) -> Callable[[Request], None]:
    """A FastAPI dependency admitting only launcher calls that carry ``scope``."""

    def dependency(request: Request) -> None:
        require_launcher(request, scope)

    return dependency


def launcher_claims(request: Request, scope: str, *, header: str = HEADER) -> dict[str, Any]:
    """Admit only a call the launcher signed for *this* instance and this scope.

    Fail-closed at every step, the absent public key included: a project nobody launched has no
    launcher to recognize, so it has no launcher-only routes to serve.
    """
    public_key = os.getenv(PUBLIC_KEY_ENV, "")
    instance = os.getenv(INSTANCE_ENV, "")
    token = request.headers.get(header, "")
    claims = _signed_claims(token, public_key) if public_key and instance and token else None
    if claims is None:
        raise HTTPException(status_code=401, detail=_DENIED)
    # Naming the audience is what stops a token from being relayed: every instance of every project
    # this launcher started holds the same public key, and differs only in which id it answers to.
    if claims.get("aud") != instance or claims.get("scope") != scope:
        raise HTTPException(status_code=401, detail=_DENIED)
    expires = claims.get("exp")
    if not isinstance(expires, int) or isinstance(expires, bool):
        raise HTTPException(status_code=401, detail=_DENIED)
    now = time.time()
    if expires + LEEWAY_SECONDS < now or expires - now > MAX_LIFETIME_SECONDS:
        raise HTTPException(status_code=401, detail=_DENIED)

    return claims


def require_launcher(request: Request, scope: str) -> None:
    """Admit a request carrying a launcher signature for this instance and scope."""
    launcher_claims(request, scope)
