"""The ``ConversationSession`` capability: what the host signs, and what it refuses to widen.

A capability is a *bearer* token that names a scope and nothing else — no table, no query, no
credential, no handle. Its whole security argument is that the scope is fixed at minting time by
the party that admitted the run, and that every field a later request could try to influence is
already inside the signature:

    ``(project, tenant, principal, conversation_id, run_id, generation, revision, mode, expires_at)``

Two consequences follow, and they are the reason this module is separate from the service:

* **No operation takes a scope argument.** :mod:`rb2.host.session` reads the conversation and
  tenant off the verified scope, never off the request. There is no parameter to forge, so
  "cross-tenant request" is not a check that could be forgotten — it is an unrepresentable state.
* **Verification is not authorization.** A token that verifies says only that *this host minted
  it*. Whether the run still holds its capability, whether the generation is current, whether the
  principal still has permission and whether the conversation still exists are re-decided against
  the store on every single operation (:meth:`~rb2.host.session.SessionAuthority.revalidate`).
  A signed token is the cheap first gate, never the last one.

**Symmetric, deliberately.** The launcher token (:mod:`rb2.serve.launcher`) is Ed25519 because
its minter and its verifier are different processes in different languages. A conversation
capability is minted and verified by the same host, so it is HMAC-SHA256 under a secret that
process holds: there is no second party to hand a public half to, and a signature nobody else
needs to check should not be one anybody else *can* check. The default secret is per-process and
random, which makes a host restart revoke every outstanding capability — the correct outcome,
since the runs they named did not survive the restart either. A deployment running several host
replicas over one store sets :envvar:`RAGBITS_SESSION_SECRET` so a capability minted by one replica
verifies at another; the run record, not the signature, still decides whether it is honoured.

The wire format is version 1's, with its own prefix so no future format and no *other* ragbits
token can ever be replayed as this one::

    ragbits1c.<base64url(claims json)>.<base64url(hmac-sha256)>
"""

from __future__ import annotations

import base64
import hmac
import json
import os
import secrets
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from typing import Any

from .errors import CapabilityExpired, CapabilityInvalid, ScopeViolation

#: Token version, and — prefixed onto the signed bytes — the domain separator. ``c`` for
#: capability: a launcher token (``ragbits1``) presented here fails on the prefix before its
#: signature is even considered, and this token presented to a launcher-only route fails there.
PREFIX = "ragbits1c"

#: Where a capability travels. ``Authorization: Bearer``, like the runtime token of agent-image
#: v2 and for the same reason: a runtime is a *client of its host*, not one of its end users.
HEADER = "authorization"
BEARER = "Bearer "

#: The shared secret, base64url or hex, when several host replicas must verify each other's
#: capabilities. Absent — the normal case — each host process mints under a random secret.
SECRET_ENV = "RAGBITS_SESSION_SECRET"

#: How long a capability lives when the caller names no budget. Short by design: expiry is
#: bounded by the turn's budget and renewal is host-initiated (ADR 0127 §3), so this is a
#: ceiling on damage, not a session length anyone should be tuning upward.
DEFAULT_TTL_SECONDS = 300

#: The longest lifetime this verifier honours whatever the claims say — the same belt-and-braces
#: bound :mod:`rb2.serve.launcher` puts on the launcher token, for the same reason: a minting
#: bug must not be able to issue an effectively permanent bearer credential.
MAX_TTL_SECONDS = 3600

#: Tolerated clock difference. Minter and verifier are the same host or its replicas, so this
#: covers skew between machines an NTP daemon keeps aligned, not network travel.
LEEWAY_SECONDS = 5


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class SessionScope:
    """Everything a capability authorizes, and the whole of it.

    Frozen and complete: a scope is never narrowed at use time (there is nothing to narrow it
    *with*) and never widened (:meth:`require` refuses rather than intersects). ``principal`` is
    ``None`` for an anonymous conversation — the only scope with no user behind it, and the one
    that can therefore never be reached by another user's capability, because a capability's
    principal is compared for equality rather than for presence.
    """

    project: str
    tenant: str
    principal: str | None
    conversation_id: str
    run_id: str
    generation: int
    revision: str
    mode: str
    issued_at: datetime
    expires_at: datetime

    def claims(self) -> dict[str, Any]:
        return {
            "project": self.project,
            "tenant": self.tenant,
            "principal": self.principal,
            "conversation": self.conversation_id,
            "run": self.run_id,
            "generation": self.generation,
            "revision": self.revision,
            "mode": self.mode,
            "iat": int(self.issued_at.timestamp()),
            "exp": int(self.expires_at.timestamp()),
        }

    @classmethod
    def from_claims(cls, claims: dict[str, Any]) -> SessionScope:
        """Rebuild a scope from verified claims, refusing anything that is not the shape this
        host mints. Every field is type-checked: the claims survived a signature check, but a
        secret shared across replicas means a *buggy* replica is still in the trust set, and a
        string where an int belongs would otherwise reach the store."""
        try:
            project, tenant = claims["project"], claims["tenant"]
            conversation_id, run_id = claims["conversation"], claims["run"]
            revision, mode = claims["revision"], claims["mode"]
            generation, issued, expires = claims["generation"], claims["iat"], claims["exp"]
            principal = claims["principal"]
        except (KeyError, TypeError) as exc:
            raise CapabilityInvalid from exc
        strings = (project, tenant, conversation_id, run_id, revision, mode)
        if not all(isinstance(value, str) and value for value in strings):
            raise CapabilityInvalid
        if principal is not None and not (isinstance(principal, str) and principal):
            raise CapabilityInvalid
        ints = (generation, issued, expires)
        if not all(isinstance(value, int) and not isinstance(value, bool) for value in ints):
            raise CapabilityInvalid
        if generation < 0:
            raise CapabilityInvalid
        return cls(
            project=project,
            tenant=tenant,
            principal=principal,
            conversation_id=conversation_id,
            run_id=run_id,
            generation=generation,
            revision=revision,
            mode=mode,
            issued_at=datetime.fromtimestamp(issued, timezone.utc),
            expires_at=datetime.fromtimestamp(expires, timezone.utc),
        )

    def require(self, **named: Any) -> None:
        """Refuse a request that names an identifier other than this scope's.

        The operations themselves take no scope arguments, so this exists for the two places a
        caller *can* still utter one: a transport that carries a routing hint, and a client
        library passing a value through. Either way the answer is :class:`ScopeViolation` — the
        request is refused, never quietly served against the bound scope, because a caller that
        believed it was addressing another conversation must not be told it succeeded.
        """
        for field, value in named.items():
            if value is None:
                continue
            if getattr(self, field) != value:
                raise ScopeViolation

    def renewed(self, *, ttl_seconds: int = DEFAULT_TTL_SECONDS, at: datetime | None = None) -> SessionScope:
        """The same scope with a fresh window. Host-initiated only: nothing a runtime sends
        reaches this, which is what keeps expiry a bound rather than a formality."""
        issued = at or now_utc()
        return replace(self, issued_at=issued, expires_at=issued + timedelta(seconds=_bounded_ttl(ttl_seconds)))

    def describe(self) -> dict:
        """What a log line or an observability span may say. No run secret, and no principal:
        the run id already identifies the turn, and identifiers belong in the record, not the
        log."""
        return {
            "project": self.project,
            "tenant": self.tenant,
            "conversation": self.conversation_id,
            "run": self.run_id,
            "generation": self.generation,
            "revision": self.revision,
            "mode": self.mode,
        }


def _bounded_ttl(ttl_seconds: int) -> int:
    if ttl_seconds <= 0:
        raise ValueError("a capability's lifetime must be positive")
    return min(ttl_seconds, MAX_TTL_SECONDS)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def new_secret() -> bytes:
    """A fresh 32-byte signing secret — what a host uses when the deployment names none."""
    return secrets.token_bytes(32)


def secret_from_env(env: dict[str, str] | None = None) -> bytes | None:
    """The deployment's shared secret, or ``None`` when each host signs for itself.

    Accepts base64url or hex and demands at least 32 bytes: a short secret on a bearer token this
    powerful is worse than the per-process default it would be replacing, so it is a boot error
    rather than a warning.
    """
    raw = (env or os.environ).get(SECRET_ENV, "").strip()
    if not raw:
        return None
    try:
        decoded = bytes.fromhex(raw) if _looks_hex(raw) else _unb64(raw)
    except ValueError as exc:
        raise ValueError(f"{SECRET_ENV} is neither base64url nor hex") from exc
    if len(decoded) < 32:
        raise ValueError(f"{SECRET_ENV} must decode to at least 32 bytes")
    return decoded


def _looks_hex(raw: str) -> bool:
    return len(raw) % 2 == 0 and all(c in "0123456789abcdefABCDEF" for c in raw)


def mint(scope: SessionScope, secret: bytes) -> str:
    """Sign a scope into a capability. The host calls this once per admitted run (and again for
    a host-initiated renewal); nothing else in the process should."""
    if not secret:
        raise ValueError("a capability cannot be minted without a signing secret")
    payload = _b64(json.dumps(scope.claims(), sort_keys=True, separators=(",", ":")).encode())
    signed = f"{PREFIX}.{payload}"
    signature = hmac.new(secret, signed.encode(), sha256).digest()
    return f"{signed}.{_b64(signature)}"


def verify(token: str, secret: bytes, *, at: datetime | None = None) -> SessionScope:
    """The scope this host signed, or a typed refusal.

    The signature is checked before a single claim is read — until it verifies, every byte in the
    token is whatever the caller chose to send — and the comparison is constant-time. Expiry is
    checked next, and separately, because an expired capability is a legitimate runtime's
    ordinary experience while a bad signature never is.
    """
    if not secret:
        # Fail closed. A host with no secret has minted nothing, so it recognises nothing.
        raise CapabilityInvalid
    signed, _, signature = token.rpartition(".")
    if not signed.startswith(f"{PREFIX}.") or not signature:
        raise CapabilityInvalid
    try:
        expected = hmac.new(secret, signed.encode(), sha256).digest()
        if not hmac.compare_digest(expected, _unb64(signature)):
            raise CapabilityInvalid
        claims = json.loads(_unb64(signed[len(PREFIX) + 1 :]))
    except CapabilityInvalid:
        raise
    # binascii.Error and json.JSONDecodeError both derive from ValueError.
    except ValueError as exc:
        raise CapabilityInvalid from exc
    if not isinstance(claims, dict):
        raise CapabilityInvalid
    scope = SessionScope.from_claims(claims)
    moment = at or now_utc()
    lifetime = (scope.expires_at - scope.issued_at).total_seconds()
    if lifetime <= 0 or lifetime > MAX_TTL_SECONDS + LEEWAY_SECONDS:
        # A lifetime this host would never mint: treat the token as not ours rather than honour it.
        raise CapabilityInvalid
    if scope.expires_at.timestamp() + LEEWAY_SECONDS < moment.timestamp():
        raise CapabilityExpired
    return scope


def bearer(headers: Any) -> str:
    """The capability out of an ``Authorization`` header mapping, or a refusal.

    Case-insensitive on the scheme, exact on the header name a Starlette/httpx mapping already
    lower-cases. An absent header is :class:`CapabilityInvalid`, not an empty string: "no
    credential" and "a bad credential" are the same answer on this surface.
    """
    raw = ""
    if headers is not None:
        raw = headers.get(HEADER) or headers.get("Authorization") or ""
    if not raw or not raw[: len(BEARER)].lower() == BEARER.lower():
        raise CapabilityInvalid
    token = raw[len(BEARER) :].strip()
    if not token:
        raise CapabilityInvalid
    return token
