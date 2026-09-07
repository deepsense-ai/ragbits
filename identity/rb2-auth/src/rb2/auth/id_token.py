"""Verifying an issuer's ID token against the keys it publishes.

The one thing in this package that turns an issuer's *assertion* into a *fact*. Everything else
here — the tenant rule, the linking rule, whether a pre-created grant may be claimed — reads claims
that arrive with a sign-in; until this module has run, those claims are whatever the response body
said they were.

**No provider knowledge, no database, no FastAPI.** A verifier that knew about sign-in providers
would be a verifier whose rules could quietly become one provider's rules. It takes a token, a set
of rules, a key source and the nonce that was minted for this flow, and answers with claims or an
exception. Both redirect providers call it the same way, and so does the launcher's Rust twin
(``launcher/ragbits/src/console_id_token.rs``), which implements the same rules against the same
spec sections.

**Asymmetric algorithms only, checked before a key is fetched.** ``alg: none`` and every ``HS*`` are
refused by :data:`_ASYMMETRIC_ALGS` at the first step, on the token's own header, before this module
will look a key up — let alone fetch one. This is not belt-and-braces: handing a published RSA
*public* key to an HMAC verifier is the key-confusion attack (RFC 8725 §3.1, §3.2), and it is the
one attack a JWKS makes possible that reading identity off a userinfo endpoint did not. Refusing the
algorithm first also means a forged ``alg: none`` token cannot cause a single outbound request.

**Rejection is not unavailability.** :class:`IdTokenRejected` means the issuer answered and the
answer is unacceptable — a 401's worth of fact. :class:`JwksUnavailable` means this server could not
obtain any key at all and does not know whether the token is good — a 502's worth. Callers map them;
this module never conflates them, because "we could not check" answering the same as "we checked and
it failed" is how a validation step becomes optional under load.

See ADR 0072.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx
from jwt import PyJWK, get_unverified_header
from jwt import decode as jwt_decode
from jwt.exceptions import InvalidTokenError, PyJWTError

logger = logging.getLogger(__name__)

#: Every algorithm this package will verify an ID token with. An allowlist, and every member is
#: asymmetric on purpose: a JWKS publishes *public* keys, so the only correct question to ask of one
#: is "did the holder of the matching private key sign this". ``HS*`` turns that question into "does
#: the caller know this public value", which everyone does, and ``none`` skips it. Neither is a
#: mistake an issuer can talk us into, because the check runs on our list, not on theirs.
_ASYMMETRIC_ALGS: tuple[str, ...] = (
    "RS256",
    "RS384",
    "RS512",
    "PS256",
    "PS384",
    "PS512",
    "ES256",
    "ES384",
    "ES512",
    "EdDSA",
)

#: Claims OIDC Core §2 makes REQUIRED in an ID token, and which this package genuinely needs. ``sub``
#: is the identity a linked row is keyed on (ADR 0056); the other four are what make the token this
#: issuer's, for this client, right now.
_REQUIRED_CLAIMS: tuple[str, ...] = ("iss", "sub", "aud", "exp", "iat")

#: How long a fetched key set is used before it is refetched on the next verification. An hour is
#: what public issuers' own ``Cache-Control`` headers typically say, and a rotation an issuer plans
#: is announced by publishing the new key alongside the old one long before it signs with it — so
#: the TTL is for the *planned* case and the unknown-``kid`` refetch is for the unplanned one.
#: Mirrored by ``JWKS_TTL`` in ``launcher/ragbits/src/console_id_token.rs``.
DEFAULT_JWKS_TTL_S = 3600.0

#: The floor under outbound JWKS requests: at most one per provider per minute, counted from the
#: last *attempt*. Without it, ``kid`` is an unauthenticated amplifier — a forged token names a key
#: nobody published, the cache misses, and this server asks the issuer, once per forged token, as
#: fast as the caller can send them. Mirrored by ``MIN_JWKS_REFETCH`` in the Rust twin.
DEFAULT_JWKS_MIN_REFETCH_S = 60.0

#: Clock tolerance for ``exp``/``nbf``/``iat``. A minute is the conventional default and matches what
#: most issuers assume of a relying party; a host whose clock has genuinely drifted further wants
#: ``OIDC_CLOCK_SKEW_S``, not a wider default for everyone.
DEFAULT_CLOCK_SKEW_S = 60.0

_JWKS_TIMEOUT_S = 10.0


class IdTokenRejected(ValueError):
    """The issuer answered and its assertion cannot be trusted.

    A 401's worth of fact, never a 502: the exchange worked, and what came back is unacceptable.
    The message names the check that failed and never contains the token.
    """


class JwksUnavailable(RuntimeError):
    """No key could be obtained, so nothing is known about the token either way.

    Distinct from :class:`IdTokenRejected` because the caller's answer differs: this is the issuer
    having a bad minute, and the next attempt may well work.
    """


@dataclass(frozen=True, slots=True)
class IdTokenRules:
    """What a token from this issuer, for this client, has to say.

    ``issuer`` is a *tuple* of accepted values, compared exactly (OIDC Core §3.1.3.7 step 2 says
    exactly, and a prefix comparison is how ``https://accounts.google.com.attacker.example`` becomes
    Google). It is plural because Google genuinely mints two spellings of its own name —
    ``https://accounts.google.com`` and the bare ``accounts.google.com`` — and a single-string rule
    would refuse real Google tokens depending on which one arrived.
    """

    issuer: tuple[str, ...]
    audience: str
    leeway_s: float = DEFAULT_CLOCK_SKEW_S

    def __post_init__(self) -> None:
        if not self.issuer or not all(self.issuer):
            raise ValueError("IdTokenRules needs at least one non-empty issuer")
        if not self.audience:
            raise ValueError("IdTokenRules needs an audience (the client id)")


async def _fetch_over_http(jwks_url: str, timeout_s: float) -> list[dict[str, Any]]:
    async with httpx.AsyncClient(timeout=timeout_s) as client:
        response = await client.get(jwks_url, headers={"Accept": "application/json"})
    if response.status_code != 200:  # noqa: PLR2004
        raise JwksUnavailable(f"{jwks_url} answered HTTP {response.status_code}")
    try:
        document = response.json()
    except (json.JSONDecodeError, ValueError) as exc:
        raise JwksUnavailable(f"{jwks_url} is not JSON") from exc
    keys = document.get("keys") if isinstance(document, dict) else None
    if not isinstance(keys, list) or not keys:
        raise JwksUnavailable(f"{jwks_url} published no keys")
    return [key for key in keys if isinstance(key, dict)]


@dataclass(eq=False)
class JwksCache:
    """The keys one issuer publishes, held for a while and refetched when a token names a new one.

    **Rotation has two shapes and this handles both.** A *planned* rotation publishes the new key
    beside the old one well before signing with it, and the TTL picks it up. An *unplanned* one —
    an issuer that rotated in an emergency — shows up as a token naming a ``kid`` we do not hold, and
    the miss triggers a refetch. The second case is why the cache cannot be a
    :class:`~asyncio.Future`-shaped once-cell the way discovery's is: endpoints do not rotate, keys
    do.

    **The floor is what makes the miss path safe.** An unknown ``kid`` is attacker-chosen — it is
    three bytes in a token anyone can mint — so "miss ⇒ fetch" is an unauthenticated amplifier
    pointed at the issuer. At most one attempt per ``min_refetch_s``, counted from the attempt rather
    than from a success, because counting successes only would let a *failing* issuer be hammered
    exactly as hard. A caller replaying a forged ``kid`` as fast as it can gets one request a minute
    at the issuer and a rejection every time.

    **Two clocks, deliberately.** ``clock`` is monotonic and measures the TTL and the floor: a wall
    clock stepped backwards by NTP would freeze the floor for the length of the step, and one stepped
    forwards would void it. The token's own ``exp``/``nbf``/``iat`` are absolute instants an issuer
    stated, so those are checked against the wall clock, inside PyJWT.

    **A failed fetch is never an answer.** The key set and its timestamp are left alone, so a good
    set outlives an issuer outage and a first fetch that failed is retried on the next sign-in —
    the same rule discovery already follows.
    """

    jwks_url: str
    timeout_s: float = _JWKS_TIMEOUT_S
    ttl_s: float = DEFAULT_JWKS_TTL_S
    min_refetch_s: float = DEFAULT_JWKS_MIN_REFETCH_S
    #: Injected in tests. The default reads the URL this cache was built for.
    fetch: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None
    clock: Callable[[], float] = time.monotonic

    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    _keys: list[dict[str, Any]] | None = field(default=None, init=False, repr=False)
    _fetched_at: float = field(default=0.0, init=False, repr=False)
    _last_attempt_at: float | None = field(default=None, init=False, repr=False)

    async def key_for(self, kid: str | None, *, alg: str) -> PyJWK:
        """The key ``kid`` names, built for ``alg``.

        ``alg`` is the *token's* header algorithm, already checked against the allowlist by
        :func:`verify_id_token`. It is passed in rather than inferred because a JWK that names no
        ``alg`` of its own would otherwise be built as ``RS256`` for any RSA key — and then a ``PS256``
        token would fail verification for the wrong reason, or worse, a key intended for one
        algorithm would be handed to another.
        """
        async with self._lock:
            now = self.clock()
            if self._keys is None or now - self._fetched_at >= self.ttl_s:
                await self._refresh_within_floor(now)

            jwk = self._lookup(kid)
            if jwk is None:
                # An unknown key id is the unplanned-rotation signal — and the forged-token signal.
                # One refetch, if the floor allows one, and then a rejection either way.
                if await self._refresh_within_floor(self.clock()):
                    jwk = self._lookup(kid)

            if jwk is None:
                if self._keys is None:
                    raise JwksUnavailable(f"no key set could be read from {self.jwks_url}")
                named = f"key id {kid!r}" if kid else "an unnamed key"
                raise IdTokenRejected(f"the issuer publishes no {named}")

        return _build_key(jwk, alg)

    def _lookup(self, kid: str | None) -> dict[str, Any] | None:
        if self._keys is None:
            return None
        if kid:
            return next((key for key in self._keys if key.get("kid") == kid), None)
        # A token with no ``kid`` is only answerable when there is nothing to choose between:
        # picking one of several published keys and hoping is not verification.
        return self._keys[0] if len(self._keys) == 1 else None

    async def _refresh_within_floor(self, now: float) -> bool:
        """Fetch, unless the floor says not yet. ``True`` only if a fetch actually replaced the set."""
        if self._last_attempt_at is not None and now - self._last_attempt_at < self.min_refetch_s:
            return False
        self._last_attempt_at = now
        fetch = self.fetch or (lambda: _fetch_over_http(self.jwks_url, self.timeout_s))
        try:
            keys = await fetch()
        except Exception:
            # Warn, do not raise: a good key set outlives an outage, and the caller's answer for
            # "no set at all" is decided in `key_for`, where both cases are visible.
            logger.warning("Could not read the key set at %s", self.jwks_url, exc_info=True)
            return False
        self._keys = keys
        self._fetched_at = self.clock()
        return True


def _build_key(jwk: dict[str, Any], alg: str) -> PyJWK:
    """A verifying key from one published JWK, or a rejection.

    Built here, per lookup, rather than eagerly for the whole set: an issuer that publishes one key
    this package cannot use — a curve it does not know, an ``oct`` entry — must not thereby break
    every sign-in, only the tokens that actually name that key.
    """
    if jwk.get("kty") == "oct":
        # A symmetric key in a *published* set. Nothing signed with a value everyone can read proves
        # anything; the allowlist already refuses `HS*`, and this refuses the key behind it.
        raise IdTokenRejected("the issuer published a symmetric key, which cannot verify anything")
    declared = jwk.get("alg")
    if declared and declared != alg:
        raise IdTokenRejected(f"the token says {alg} and the key it names is published for {declared}")
    try:
        return PyJWK(jwk, algorithm=alg)
    except PyJWTError as exc:
        raise IdTokenRejected(f"the key the token names is unusable for {alg}") from exc


async def verify_id_token(
    token: str,
    *,
    rules: IdTokenRules,
    keys: JwksCache,
    nonce: str,
) -> dict[str, Any]:
    """The claims of ``token``, if every one of OIDC Core §3.1.3.7's checks passes.

    The order matters and is not the spec's listing order. The algorithm is checked *first*, off the
    token's own header, because reading a header is not trusting it and because refusing the
    algorithm before a key lookup means a forged ``alg: none`` token cannot cause an outbound
    request. Everything after that runs against a signature that has already been verified.

    ``at_hash`` is deliberately not checked. §3.1.3.7's own note excuses it when the token arrived
    from the token endpoint over TLS rather than through the browser, and that is the only way a
    token reaches this function.
    """
    if not nonce:
        raise IdTokenRejected("no nonce was minted for this sign-in")

    # Step 6: the algorithm, before anything else exists to attack.
    try:
        header = get_unverified_header(token)
    except PyJWTError as exc:
        raise IdTokenRejected("the token is not a well-formed JWS") from exc
    alg = header.get("alg")
    if alg not in _ASYMMETRIC_ALGS:
        raise IdTokenRejected(f"{alg!r} is not an algorithm this server verifies with")

    key = await keys.key_for(header.get("kid"), alg=alg)

    # Steps 1-5, 7, 9, 10: the signature, then the claims that make the token this issuer's, for
    # this client, right now.
    try:
        claims = jwt_decode(
            token,
            key,  # type: ignore[arg-type]  # PyJWT accepts a PyJWK; its stub is narrower.
            algorithms=[alg],
            audience=rules.audience,
            issuer=list(rules.issuer),
            leeway=rules.leeway_s,
            options={
                "require": list(_REQUIRED_CLAIMS),
                "verify_signature": True,
                "verify_exp": True,
                "verify_nbf": True,
                "verify_iat": True,
                "verify_aud": True,
                "verify_iss": True,
            },
        )
    except InvalidTokenError as exc:
        # `str(exc)` is PyJWT's own wording for the failed check ("Signature has expired",
        # "Audience doesn't match") and contains no part of the token.
        raise IdTokenRejected(f"the id token did not verify: {exc}") from exc

    _check_authorized_party(claims, rules.audience)

    # Step 11 (§15.5.2): the nonce this flow minted, and no other flow's.
    presented = claims.get("nonce")
    if not isinstance(presented, str) or not hmac.compare_digest(presented.encode("utf-8"), nonce.encode("utf-8")):
        raise IdTokenRejected("the id token carries no nonce, or not the one this sign-in minted")

    return claims


def _check_authorized_party(claims: dict[str, Any], audience: str) -> None:
    """OIDC Core §3.1.3.7 steps 4-5, which PyJWT does not do.

    ``aud`` may name several parties; ``azp`` names the one the token was issued *for*. Without this,
    a token an issuer minted for another client of the same deployment — and that listed us among its
    audiences — would sign that client's user in here.
    """
    aud = claims.get("aud")
    azp = claims.get("azp")
    if isinstance(aud, Sequence) and not isinstance(aud, str) and len(aud) > 1:
        if not azp:
            raise IdTokenRejected("the id token names several audiences and no authorized party")
    if azp is not None and azp != audience:
        raise IdTokenRejected("the id token was issued for a different client")
