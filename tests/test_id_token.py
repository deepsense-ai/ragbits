"""The ID-token verifier and the key cache behind it (ADR 0072).

Two things are worth pinning here, and they are different in kind. The first is that every check
OIDC Core §3.1.3.7 lists actually runs and actually refuses — including the two nobody notices until
they are missing, the algorithm allowlist and the authorized party. The second is that the *cache*
behaves under an attacker rather than only under an issuer: an unknown ``kid`` is three bytes in a
token anyone can mint, so "miss ⇒ fetch" has to be floored, and a fetch that failed must never be
mistaken for an answer.

Nothing here builds an app or touches the database. The verifier knows nothing about providers, and
these tests keep it that way.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from rb2.auth.id_token import (
    IdTokenRejected,
    IdTokenRules,
    JwksCache,
    JwksUnavailable,
    verify_id_token,
)

ISSUER = "https://id.example.com"
JWKS_URL = f"{ISSUER}/jwks.json"
AUDIENCE = "client-abc"
NONCE = "nonce-for-this-flow"

#: A sentinel for "this claim is not in the token at all", which is a different token from one whose
#: claim is ``None`` — ``None`` is a value an issuer sent, absence is a claim it never made.
_ABSENT = object()

_EC_KEY = ec.generate_private_key(ec.SECP256R1())
_RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _jwk(key, kid: str, *, alg: str | None = None) -> dict:
    """The public half of ``key`` as a JWK, exactly as an issuer would publish it."""
    name = "ES256" if isinstance(key, ec.EllipticCurvePrivateKey) else "RS256"
    document = jwt.algorithms.get_default_algorithms()[name].to_jwk(key.public_key(), as_dict=True)
    document["kid"] = kid
    if alg:
        document["alg"] = alg
    return document


def _token(key=_EC_KEY, *, kid: str = "k1", alg: str = "ES256", **overrides) -> str:
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "sub": "user-1",
        "aud": AUDIENCE,
        "exp": now + 300,
        "iat": now,
        "nonce": NONCE,
        "email": "ada@corp.example",
        "email_verified": True,
        **overrides,
    }
    for name, value in list(claims.items()):
        if value is _ABSENT:
            del claims[name]
    headers = {} if kid is None else {"kid": kid}
    return jwt.encode(claims, key, algorithm=alg, headers=headers)


def _hmac_jws(claims: dict, *, secret: bytes, kid: str) -> str:
    """An HS256 token over ``secret``, built without PyJWT's own refusal to use a public key."""
    encode = lambda raw: base64.urlsafe_b64encode(raw).rstrip(b"=")  # noqa: E731
    signed = (
        encode(json.dumps({"alg": "HS256", "typ": "JWT", "kid": kid}).encode())
        + b"."
        + encode(json.dumps(claims).encode())
    )
    signature = encode(hmac.new(secret, signed, hashlib.sha256).digest())
    return (signed + b"." + signature).decode("ascii")


def _rules(**overrides) -> IdTokenRules:
    return IdTokenRules(**{"issuer": (ISSUER,), "audience": AUDIENCE, **overrides})


def _cache(keys: list[dict] | None = None, **overrides) -> JwksCache:
    """A cache over a canned key set, counting its own fetches. No network, no real clock.

    ``cache.published`` is read at fetch time, not at build time, so a test can rotate the issuer's
    keys under a live cache the way an issuer does.
    """
    published = [_jwk(_EC_KEY, "k1")] if keys is None else keys

    async def fetch() -> list[dict]:
        cache.calls.append(1)
        return list(cache.published)

    cache = JwksCache(jwks_url=JWKS_URL, fetch=fetch, **overrides)
    cache.published = published
    cache.calls = []
    return cache


# -- the checks §3.1.3.7 lists ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_token_signed_by_a_published_key_yields_its_claims():
    claims = await verify_id_token(_token(), rules=_rules(), keys=_cache(), nonce=NONCE)
    assert claims["sub"] == "user-1"
    assert claims["email"] == "ada@corp.example"


@pytest.mark.asyncio
async def test_an_rsa_token_verifies_against_an_rsa_key():
    """RS256 as well as ES256 — the allowlist is not one algorithm with company."""
    keys = _cache([_jwk(_RSA_KEY, "r1")])
    claims = await verify_id_token(_token(_RSA_KEY, kid="r1", alg="RS256"), rules=_rules(), keys=keys, nonce=NONCE)
    assert claims["sub"] == "user-1"


@pytest.mark.asyncio
async def test_an_alg_none_token_is_refused_before_a_key_is_fetched():
    """The header is read, the algorithm is refused, and no request leaves this process.

    An unsigned token that could still cost an outbound round trip would make `alg: none` a
    denial-of-service against the issuer even though it never signs anyone in.
    """
    unsigned = jwt.encode({"iss": ISSUER, "sub": "x"}, key="", algorithm="none")
    keys = _cache()
    with pytest.raises(IdTokenRejected, match="not an algorithm"):
        await verify_id_token(unsigned, rules=_rules(), keys=keys, nonce=NONCE)
    assert keys.calls == []


@pytest.mark.asyncio
async def test_an_hmac_token_cannot_borrow_a_published_public_key():
    """Key confusion (RFC 8725 §3.1): the attack a JWKS makes possible and userinfo did not.

    A published RSA *public* key is a value the caller has. Handed to an HMAC verifier it becomes a
    shared secret, and anyone can mint a token with it.
    """
    # Hand-rolled, because PyJWT's *encoder* refuses to make this token — a guard the attacker
    # simply does not run. The verifier is what has to refuse it, and that is what is under test.
    published = _RSA_KEY.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    forged = _hmac_jws({"iss": ISSUER, "sub": "x", "aud": AUDIENCE}, secret=published, kid="r1")
    keys = _cache([_jwk(_RSA_KEY, "r1")])
    with pytest.raises(IdTokenRejected, match="not an algorithm"):
        await verify_id_token(forged, rules=_rules(), keys=keys, nonce=NONCE)
    assert keys.calls == []


@pytest.mark.asyncio
async def test_a_symmetric_published_key_verifies_nothing():
    """Belt to the allowlist's braces: an `oct` entry in a published set is refused on its own."""
    secret = base64.urlsafe_b64encode(b"a" * 32).rstrip(b"=").decode()
    keys = _cache([{"kty": "oct", "kid": "k1", "k": secret}])
    with pytest.raises(IdTokenRejected, match="symmetric"):
        await verify_id_token(_token(), rules=_rules(), keys=keys, nonce=NONCE)


@pytest.mark.asyncio
async def test_a_key_published_for_another_algorithm_is_refused():
    keys = _cache([_jwk(_EC_KEY, "k1", alg="ES384")])
    with pytest.raises(IdTokenRejected, match="published for ES384"):
        await verify_id_token(_token(), rules=_rules(), keys=keys, nonce=NONCE)


@pytest.mark.asyncio
async def test_a_token_signed_by_an_unpublished_key_is_refused():
    other = ec.generate_private_key(ec.SECP256R1())
    with pytest.raises(IdTokenRejected, match="did not verify"):
        await verify_id_token(_token(other), rules=_rules(), keys=_cache(), nonce=NONCE)


@pytest.mark.asyncio
async def test_a_token_for_another_audience_is_refused():
    with pytest.raises(IdTokenRejected, match="did not verify"):
        await verify_id_token(_token(aud="someone-else"), rules=_rules(), keys=_cache(), nonce=NONCE)


@pytest.mark.asyncio
async def test_an_aud_list_without_an_azp_is_refused():
    """§3.1.3.7 steps 4-5, which PyJWT does not do: several audiences need an authorized party."""
    token = _token(aud=[AUDIENCE, "another-client"])
    with pytest.raises(IdTokenRejected, match="no authorized party"):
        await verify_id_token(token, rules=_rules(), keys=_cache(), nonce=NONCE)


@pytest.mark.asyncio
async def test_a_token_authorized_for_another_client_is_refused():
    """The sibling-client attack: our id is in `aud`, but the token was minted for someone else."""
    token = _token(aud=[AUDIENCE, "another-client"], azp="another-client")
    with pytest.raises(IdTokenRejected, match="different client"):
        await verify_id_token(token, rules=_rules(), keys=_cache(), nonce=NONCE)


@pytest.mark.asyncio
async def test_an_aud_list_naming_us_as_the_authorized_party_is_accepted():
    token = _token(aud=[AUDIENCE, "another-client"], azp=AUDIENCE)
    assert (await verify_id_token(token, rules=_rules(), keys=_cache(), nonce=NONCE))["sub"] == "user-1"


@pytest.mark.asyncio
async def test_a_token_from_another_issuer_is_refused():
    with pytest.raises(IdTokenRejected, match="did not verify"):
        await verify_id_token(_token(iss="https://evil.example"), rules=_rules(), keys=_cache(), nonce=NONCE)


@pytest.mark.asyncio
async def test_the_issuer_is_compared_exactly_not_by_prefix():
    """`https://id.example.com.attacker.example` starts with the configured issuer and is not it."""
    token = _token(iss=f"{ISSUER}.attacker.example")
    with pytest.raises(IdTokenRejected, match="did not verify"):
        await verify_id_token(token, rules=_rules(), keys=_cache(), nonce=NONCE)


@pytest.mark.asyncio
async def test_either_of_an_issuers_two_spellings_is_accepted():
    """Google mints both `https://accounts.google.com` and the bare host, hence a tuple of issuers."""
    rules = _rules(issuer=(ISSUER, "id.example.com"))
    token = _token(iss="id.example.com")
    assert (await verify_id_token(token, rules=rules, keys=_cache(), nonce=NONCE))["sub"] == "user-1"


@pytest.mark.asyncio
async def test_an_expired_token_is_refused_and_the_skew_is_the_configured_one():
    now = int(time.time())
    stale = _token(exp=now - 30, iat=now - 330)
    assert (await verify_id_token(stale, rules=_rules(leeway_s=60), keys=_cache(), nonce=NONCE))["sub"] == "user-1"
    with pytest.raises(IdTokenRejected, match="did not verify"):
        await verify_id_token(stale, rules=_rules(leeway_s=5), keys=_cache(), nonce=NONCE)


@pytest.mark.asyncio
async def test_a_token_that_is_not_yet_valid_is_refused():
    now = int(time.time())
    with pytest.raises(IdTokenRejected, match="did not verify"):
        await verify_id_token(_token(nbf=now + 600), rules=_rules(), keys=_cache(), nonce=NONCE)


@pytest.mark.asyncio
async def test_a_token_issued_in_the_future_is_refused():
    now = int(time.time())
    with pytest.raises(IdTokenRejected, match="did not verify"):
        await verify_id_token(_token(iat=now + 600, exp=now + 900), rules=_rules(), keys=_cache(), nonce=NONCE)


@pytest.mark.asyncio
@pytest.mark.parametrize("claim", ["iss", "sub", "aud", "exp", "iat"])
async def test_a_token_missing_a_required_claim_is_refused(claim):
    with pytest.raises(IdTokenRejected, match="did not verify"):
        await verify_id_token(_token(**{claim: _ABSENT}), rules=_rules(), keys=_cache(), nonce=NONCE)


@pytest.mark.asyncio
async def test_a_nonce_that_does_not_match_the_stored_one_is_refused():
    with pytest.raises(IdTokenRejected, match="nonce"):
        await verify_id_token(_token(nonce="another-flows-nonce"), rules=_rules(), keys=_cache(), nonce=NONCE)


@pytest.mark.asyncio
async def test_a_token_without_a_nonce_is_refused():
    """Absent is not "no replay protection asked for": the router mints one for every sign-in."""
    with pytest.raises(IdTokenRejected, match="nonce"):
        await verify_id_token(_token(nonce=_ABSENT), rules=_rules(), keys=_cache(), nonce=NONCE)


@pytest.mark.asyncio
async def test_a_verification_with_no_nonce_to_compare_is_refused():
    """A caller that lost the flow's nonce must not thereby verify without one."""
    with pytest.raises(IdTokenRejected, match="no nonce"):
        await verify_id_token(_token(), rules=_rules(), keys=_cache(), nonce="")


@pytest.mark.asyncio
async def test_a_token_that_is_not_a_jws_is_refused():
    with pytest.raises(IdTokenRejected, match="well-formed"):
        await verify_id_token("not.a.token", rules=_rules(), keys=_cache(), nonce=NONCE)


def test_rules_refuse_to_be_built_without_an_issuer_or_an_audience():
    with pytest.raises(ValueError, match="issuer"):
        IdTokenRules(issuer=(), audience=AUDIENCE)
    with pytest.raises(ValueError, match="audience"):
        IdTokenRules(issuer=(ISSUER,), audience="")


# -- the key cache ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_key_set_is_fetched_once_and_reused():
    keys = _cache()
    for _ in range(3):
        await verify_id_token(_token(), rules=_rules(), keys=keys, nonce=NONCE)
    assert keys.calls == [1]


@pytest.mark.asyncio
async def test_concurrent_verifications_share_one_fetch():
    keys = _cache()
    results = await asyncio.gather(
        *(verify_id_token(_token(), rules=_rules(), keys=keys, nonce=NONCE) for _ in range(8))
    )
    assert keys.calls == [1]
    assert all(claims["sub"] == "user-1" for claims in results)


@pytest.mark.asyncio
async def test_an_unknown_kid_refetches_the_key_set_once():
    """The unplanned-rotation path: the issuer signed with a key we have never seen."""
    now = [0.0]
    keys = _cache(clock=lambda: now[0])
    await verify_id_token(_token(), rules=_rules(), keys=keys, nonce=NONCE)
    assert keys.calls == [1]

    rotated = ec.generate_private_key(ec.SECP256R1())
    keys.published = [_jwk(rotated, "k2")]
    now[0] += 120  # past the floor, well inside the TTL
    claims = await verify_id_token(_token(rotated, kid="k2"), rules=_rules(), keys=keys, nonce=NONCE)
    assert claims["sub"] == "user-1"
    assert keys.calls == [1, 1]


@pytest.mark.asyncio
async def test_an_unknown_kid_cannot_hammer_the_issuer():
    """The floor. A forged `kid` is attacker-chosen, so the miss path is an amplifier without it.

    Fifty forged tokens inside one minute cost the issuer one request and the caller fifty
    rejections — not fifty requests.
    """
    now = [0.0]
    keys = _cache(clock=lambda: now[0])
    forged = ec.generate_private_key(ec.SECP256R1())
    for _ in range(50):
        with pytest.raises(IdTokenRejected, match="publishes no key"):
            await verify_id_token(_token(forged, kid="nope"), rules=_rules(), keys=keys, nonce=NONCE)
        now[0] += 0.5
    assert len(keys.calls) == 1


@pytest.mark.asyncio
async def test_the_floor_counts_attempts_not_successes():
    """A failing issuer must be protected exactly as hard as a succeeding one.

    Counting successes would leave an issuer that is already down being asked once per forged token.
    """
    now = [0.0]
    attempts: list[int] = []

    async def failing() -> list[dict]:
        attempts.append(1)
        raise RuntimeError("the issuer is down")

    keys = JwksCache(jwks_url=JWKS_URL, fetch=failing, clock=lambda: now[0])
    for _ in range(20):
        with pytest.raises(JwksUnavailable):
            await verify_id_token(_token(), rules=_rules(), keys=keys, nonce=NONCE)
        now[0] += 1
    assert len(attempts) == 1


@pytest.mark.asyncio
async def test_a_key_rotated_at_the_issuer_is_picked_up_after_the_ttl():
    """The planned-rotation path: same `kid` reused for a new key, no miss to trigger a refetch."""
    now = [0.0]
    keys = _cache(clock=lambda: now[0])
    await verify_id_token(_token(), rules=_rules(), keys=keys, nonce=NONCE)

    rotated = ec.generate_private_key(ec.SECP256R1())
    keys.published = [_jwk(rotated, "k1")]
    now[0] += 30  # inside the TTL: the old key is still what we hold, so the new one fails
    with pytest.raises(IdTokenRejected, match="did not verify"):
        await verify_id_token(_token(rotated), rules=_rules(), keys=keys, nonce=NONCE)

    now[0] += 3600  # past it
    assert (await verify_id_token(_token(rotated), rules=_rules(), keys=keys, nonce=NONCE))["sub"] == "user-1"


@pytest.mark.asyncio
async def test_a_failed_fetch_is_not_cached_as_an_answer():
    """A good key set outlives an issuer's bad minute, and a first failure is retried, not stored."""
    now = [0.0]
    outcomes: list = [RuntimeError("down"), [_jwk(_EC_KEY, "k1")]]

    async def flaky() -> list[dict]:
        result = outcomes.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    keys = JwksCache(jwks_url=JWKS_URL, fetch=flaky, clock=lambda: now[0])
    with pytest.raises(JwksUnavailable):
        await verify_id_token(_token(), rules=_rules(), keys=keys, nonce=NONCE)
    now[0] += 120
    assert (await verify_id_token(_token(), rules=_rules(), keys=keys, nonce=NONCE))["sub"] == "user-1"


@pytest.mark.asyncio
async def test_an_outage_after_a_good_fetch_keeps_signing_people_in():
    now = [0.0]
    calls: list[int] = []

    async def flaky() -> list[dict]:
        calls.append(1)
        if len(calls) > 1:
            raise RuntimeError("down")
        return [_jwk(_EC_KEY, "k1")]

    keys = JwksCache(jwks_url=JWKS_URL, fetch=flaky, clock=lambda: now[0])
    await verify_id_token(_token(), rules=_rules(), keys=keys, nonce=NONCE)
    now[0] += 7200  # two TTLs later, and every refetch since has failed
    assert (await verify_id_token(_token(), rules=_rules(), keys=keys, nonce=NONCE))["sub"] == "user-1"


@pytest.mark.asyncio
async def test_a_key_set_with_several_keys_and_no_kid_is_refused():
    """Picking one of several published keys and hoping is not verification."""
    keys = _cache([_jwk(_EC_KEY, "k1"), _jwk(_RSA_KEY, "r1")])
    with pytest.raises(IdTokenRejected, match="unnamed key"):
        await verify_id_token(_token(kid=None), rules=_rules(), keys=keys, nonce=NONCE)


@pytest.mark.asyncio
async def test_a_lone_published_key_answers_a_token_with_no_kid():
    keys = _cache([_jwk(_EC_KEY, "k1")])
    assert (await verify_id_token(_token(kid=None), rules=_rules(), keys=keys, nonce=NONCE))["sub"] == "user-1"


@pytest.mark.asyncio
async def test_one_unusable_published_key_does_not_break_the_others():
    """An issuer that publishes a curve this package cannot use breaks tokens naming *that* key only."""
    keys = _cache([{"kty": "OKP", "crv": "X25519", "x": "aaaa", "kid": "weird"}, _jwk(_EC_KEY, "k1")])
    assert (await verify_id_token(_token(), rules=_rules(), keys=keys, nonce=NONCE))["sub"] == "user-1"


def test_the_cache_defaults_match_the_launcher_plane():
    """The launcher runs the same rules in Rust and cannot share these constants, so they are pinned.

    ``JWKS_TTL`` and ``MIN_JWKS_REFETCH`` in ``launcher/ragbits/src/console_id_token.rs`` carry the
    same two numbers, and a test on each side names the other.
    """
    from rb2.auth.id_token import DEFAULT_CLOCK_SKEW_S, DEFAULT_JWKS_MIN_REFETCH_S, DEFAULT_JWKS_TTL_S

    assert (DEFAULT_JWKS_TTL_S, DEFAULT_JWKS_MIN_REFETCH_S, DEFAULT_CLOCK_SKEW_S) == (3600.0, 60.0, 60.0)
