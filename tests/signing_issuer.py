"""A stand-in issuer that actually signs, for every test of a redirect sign-in (ADR 0072).

Since the ID token is the identity, a test double that hands back ``{"access_token": "at-1"}`` no
longer stands in for an issuer at all — the flow refuses it, correctly, and the test fails for a
reason that has nothing to do with what it was checking. So the double signs: one EC key generated
per process, a key set at a URL, and a ``/token`` response carrying a real RS/ES-signed token.

Shared by ``test_oidc_provider.py``, ``test_corp_sso_audit.py``, ``test_serve_auth.py`` and
``test_auth_providers.py`` rather than copied into each: four private copies of "what a valid token
looks like" is four places for the definition to drift, and the point of most of these tests is that
an *invalid* one is refused, which is only meaningful against one agreed valid one.
"""

from __future__ import annotations

import time

import jwt
from cryptography.hazmat.primitives.asymmetric import ec

#: One key for the whole test session. Regenerating per test would cost a keygen per case and prove
#: nothing extra — rotation is exercised deliberately, in `test_id_token.py`, against a fake clock.
_KEY = ec.generate_private_key(ec.SECP256R1())
KID = "test-key-1"
ALG = "ES256"

#: Absent, as distinct from present-and-``None``. A claim an issuer never made is not a claim it made
#: emptily, and several of these tests turn on exactly that difference.
ABSENT = object()


def jwks() -> dict:
    """The key set this issuer publishes, in the shape a real ``jwks_uri`` answers with."""
    published = jwt.algorithms.get_default_algorithms()[ALG].to_jwk(_KEY.public_key(), as_dict=True)
    return {"keys": [{**published, "kid": KID, "use": "sig", "alg": ALG}]}


#: The identity a token asserts when a caller does not say. Only used when no explicit ``claims`` is
#: given: a caller that passes a claims dict means *those* claims and no others, because "the issuer
#: never sent `email_verified`" is a case several tests turn on and a helpful default would erase it.
DEFAULT_IDENTITY = {"sub": "abc", "email": "ada@corp.example", "email_verified": True, "name": "Ada"}


def id_token(
    *, issuer: str, audience: str, nonce: str, claims: dict | None = None, key=None, kid: str = KID, **overrides
) -> str:
    """A signed ID token from ``issuer`` for ``audience``, carrying ``nonce`` and an identity.

    ``claims`` replaces the whole default identity; ``overrides`` edits whatever is left, and
    :data:`ABSENT` removes a claim rather than nulling it. ``key``/``kid`` are overridable so a test
    can mint the token an attacker would: signed by a key the issuer never published, or naming one
    it does not hold.
    """
    now = int(time.time())
    payload = {
        "iss": issuer,
        "aud": audience,
        "exp": now + 300,
        "iat": now,
        "nonce": nonce,
        **(DEFAULT_IDENTITY if claims is None else claims),
        **overrides,
    }
    return jwt.encode(
        {name: value for name, value in payload.items() if value is not ABSENT},
        key or _KEY,
        algorithm=ALG,
        headers={"kid": kid},
    )


def token_response(*, issuer: str, audience: str, nonce: str, **overrides) -> dict:
    """What a conformant token endpoint answers a code with (OIDC Core §3.1.3.3)."""
    return {
        "access_token": "at-1",
        "token_type": "Bearer",
        "expires_in": 3600,
        "id_token": id_token(issuer=issuer, audience=audience, nonce=nonce, **overrides),
    }


def unpublished_key():
    """A key this issuer never published — for the forged-signature cases."""
    return ec.generate_private_key(ec.SECP256R1())
