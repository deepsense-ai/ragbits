"""Adversarial audit of the corp (generic OIDC) sign-in path and the grants it adopts.

The feature under test, stated as the model these tests hold it to:

**The grant state machine** (retired record 0069; current contract: ADR 0237). An operator writes a grant
against an *address* before its owner has ever signed in. It is `pending`, carries roles, and is the very row
that address will
own — one person is one account, whichever provider they arrive through.

    PENDING --(verified sign-in, matching address, ANY provider)--> CLAIMED (roles kept, in place)
    PENDING --(unverified sign-in, same address)------------------> PENDING (sign-in refused)
    PENDING --(sign-in as another address)------------------------> PENDING (untouched)
    CLAIMED --(a second provider, verified)-----------------------> the same row, one more identity

**What is trusted, and from whom.** `sub` is the *identity* — the key of `auth/identities`, which
resolves to an account — and `email` is the account key itself. `email_verified` is the issuer's
assertion that this signer owns it, and it is what licenses linking at all. The issuer is trusted for all
three *after* discovery has been pinned to the
configured `OIDC_ISSUER`. Everything else — the CSRF state, the role vocabulary, who may write a
grant — is ours to check.

Run: `uv run pytest tests/test_corp_sso_audit.py -q`
"""

from __future__ import annotations

import asyncio
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx
import signing_issuer
from auth_protocol import complete_provider, principal_route, start_provider
from fastapi.testclient import TestClient
from rb2.auth import AuthSessionStore, OidcSignInProvider, PasswordSignInProvider, auth
from rb2.auth.oidc import OidcDiscoveryError
from rb2.auth.session_store import AccountLinkRequired
from rb2.serve.app import build_fastapi_app
from rb2.serve.launcher import SCOPE_ADMIN
from rb2.web import WebChannel

ISSUER = "https://id.corp.example"
DISCOVERY = f"{ISSUER}/.well-known/openid-configuration"
AUTHORIZE = f"{ISSUER}/authorize"
TOKEN = f"{ISSUER}/oauth/token"
USERINFO = f"{ISSUER}/userinfo"
JWKS = f"{ISSUER}/jwks.json"

GOOGLE_ISSUER = "https://id.other.example"
GOOGLE_DISCOVERY = f"{GOOGLE_ISSUER}/.well-known/openid-configuration"


def _document(issuer: str = ISSUER, **overrides) -> dict:
    return {
        "issuer": issuer,
        "authorization_endpoint": f"{issuer}/authorize",
        "token_endpoint": f"{issuer}/oauth/token",
        "userinfo_endpoint": f"{issuer}/userinfo",
        "jwks_uri": f"{issuer}/jwks.json",
        **overrides,
    }


@pytest.fixture
def _clean_env(monkeypatch, tenant):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("BASE_URL", "http://localhost:8100")
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    for var in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "LOCAL_PASSWORD_AUTH", "OIDC_ISSUER", "AUTH_ROLES"):
        monkeypatch.delenv(var, raising=False)


def corp(**overrides) -> OidcSignInProvider:
    return OidcSignInProvider(
        **{
            "name": "corp",
            "issuer": ISSUER,
            "client_id": "corp-client",
            "client_secret": "corp-secret",
            "redirect_uri": "http://localhost:8100/api/auth/callback/corp",
            **overrides,
        }
    )


def second_issuer() -> OidcSignInProvider:
    """A *different* provider at a different issuer — stands in for "Google" for the isolation
    tests, without needing a Google client configured."""
    return OidcSignInProvider(
        name="other",
        issuer=GOOGLE_ISSUER,
        client_id="other-client",
        client_secret="other-secret",
        redirect_uri="http://localhost:8100/api/auth/callback/other",
    )


@pytest.fixture
def client(_clean_env, db_conn):
    app = build_fastapi_app(
        adapters={},
        db=db_conn,
        extensions={
            "auth": auth([corp(), second_issuer(), PasswordSignInProvider()]),
            "web": WebChannel().extension(),
        },
    )
    principal_route(app)
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def store(db_conn):
    return AuthSessionStore(db_conn)


#: Which client id each test issuer mints tokens for. `aud` is checked (OIDC Core §3.1.3.7 step 3),
#: so a double that signs for the wrong one is refused — correctly, and unhelpfully, unless it is
#: the thing under test.
CLIENT_IDS = {ISSUER: "corp-client", GOOGLE_ISSUER: "other-client"}


def mock_token(
    claims: dict, *, issuer: str = ISSUER, token_status: int = 200, nonce: str = "", **grant: object
) -> None:
    """The token endpoint's answer: a *signed* ID token carrying `claims` (ADR 0072).

    `grant` overrides what the response body holds — a test that wants no `id_token` at all, or one
    signed by a key the issuer never published, says so here.
    """
    body = {
        "access_token": "at-1",
        "token_type": "Bearer",
        "id_token": signing_issuer.id_token(issuer=issuer, audience=CLIENT_IDS[issuer], nonce=nonce, claims=claims),
        **grant,
    }
    respx.post(f"{issuer}/oauth/token").mock(
        return_value=httpx.Response(token_status, json={k: v for k, v in body.items() if v is not None})
    )


def mock_idp(claims: dict, *, issuer: str = ISSUER, token_status: int = 200, nonce: str = "", **grant) -> None:
    """A cooperative IdP: its discovery document, its published keys, and a signed grant.

    Call inside a `respx.mock` block. Userinfo is *not* mocked, and that is deliberate — nothing
    reads it any more, so a double that served it would hide a regression rather than catch one.
    """
    respx.get(f"{issuer}/.well-known/openid-configuration").mock(
        return_value=httpx.Response(200, json=_document(issuer))
    )
    respx.get(f"{issuer}/jwks.json").mock(return_value=httpx.Response(200, json=signing_issuer.jwks()))
    mock_token(claims, issuer=issuer, token_status=token_status, nonce=nonce, **grant)


def nonce_of(authorize_url: str) -> str:
    """The nonce the router minted for this flow, read where the issuer would read it.

    The stored copy never leaves the server (that is what makes it binding), so a cooperative test
    issuer learns it the only way a real one does: off the authorization request.
    """
    return parse_qs(urlsplit(authorize_url).query)["nonce"][0]


def sign_in(client: TestClient, provider: str, claims: dict, *, issuer: str = ISSUER, **grant):
    """One full browser round trip: authorize -> issuer -> callback. Returns the callback response."""
    with respx.mock:
        mock_idp(claims, issuer=issuer)
        started = start_provider(client, provider)
        mock_token(claims, issuer=issuer, nonce=nonce_of(started["authorize_url"]), **grant)
        return complete_provider(client, provider)


async def directory(store: AuthSessionStore) -> dict[str, dict]:
    """The directory keyed by **address**, which is what these tests are about.

    Keyed on the address rather than the account id because an id is allocated under ADR 0071 and
    carries no meaning a test can assert on; every question here — did a second row appear, did
    this grant get claimed, did two issuers land on one account — is a question about addresses.
    """
    rows, _ = await store.list_users()
    return {row["email"]: row for row in rows if row.get("email")}


# =================================================================================================
# A. The grant state machine
# =================================================================================================


@pytest.mark.asyncio
async def test_a1_verified_sign_in_claims_the_grant(client, store):
    """The grant row *is* the account row now (retired record 0069; current contract: ADR 0237), so claiming
    it is clearing `pending`.
    """
    grant = await store.create_pending_user(email="a1-carol@corp.example", name="Carol", roles=["admin"])
    assert grant["pending"] is True
    assert grant["email"] == "a1-carol@corp.example", "the grant names the address"

    response = sign_in(client, "corp", {"sub": "c-1", "email": "a1-carol@corp.example", "email_verified": True})
    assert response.status_code == 302  # noqa: PLR2004

    rows = await directory(store)
    assert [k for k in rows if k.endswith("carol@corp.example")] == ["a1-carol@corp.example"], (
        "claimed in place — never two rows for one person"
    )
    assert rows["a1-carol@corp.example"]["roles"] == ["admin"], "the operator's grant survives"
    assert rows["a1-carol@corp.example"].get("pending") is not True


@pytest.mark.asyncio
async def test_a2_an_unverified_sign_in_is_refused_and_leaves_the_grant(client, store):
    """Linking is by address, so an issuer that will not verify it reaches nothing at all.

    This used to create a second, roleless row keyed on `sub`. That row was the duplicate account
    this decision removes — and creating it on an unverified assertion is precisely what must not
    happen now that the address is the key.
    """
    grant = await store.create_pending_user(email="dave@corp.example", name="Dave", roles=["admin"])

    response = sign_in(client, "corp", {"sub": "d-1", "email": "dave@corp.example", "email_verified": False})
    assert response.status_code == 401  # noqa: PLR2004

    rows = await directory(store)
    assert [k for k in rows if "dave" in k] == ["dave@corp.example"], "no second row was created"
    assert rows[grant["email"]]["pending"] is True, "refusing a claim must not burn the grant"
    assert rows[grant["email"]]["roles"] == ["admin"]


@pytest.mark.asyncio
async def test_a3_an_absent_email_verified_claim_is_unverified(client, store):
    """A claim the issuer did not make is not one to assume — it must fail closed."""
    grant = await store.create_pending_user(email="erin@corp.example", name="Erin", roles=["admin"])

    assert sign_in(client, "corp", {"sub": "e-1", "email": "erin@corp.example"}).status_code == 401  # noqa: PLR2004

    rows = await directory(store)
    assert rows[grant["email"]]["pending"] is True


@pytest.mark.asyncio
async def test_a4_a_later_verified_sign_in_still_claims_the_grant(client, store):
    """The unverified attempt must not consume the grant."""
    grant = await store.create_pending_user(email="frank@corp.example", name="Frank", roles=["admin"])

    sign_in(client, "corp", {"sub": "f-1", "email": "frank@corp.example", "email_verified": False})
    rows = await directory(store)
    assert rows[grant["email"]]["pending"] is True

    sign_in(client, "corp", {"sub": "f-1", "email": "frank@corp.example", "email_verified": True})

    rows = await directory(store)
    assert rows["frank@corp.example"]["roles"] == ["admin"], "the same person, now verified, gets the grant"
    assert rows["frank@corp.example"].get("pending") is not True


@pytest.mark.asyncio
async def test_a5_a_second_provider_links_to_the_same_account(client, store):
    """The requirement retired record 0069; current contract: ADR 0237 exists for: one person, one row,
    several ways in.
    """
    sign_in(client, "corp", {"sub": "a5-corp", "email": "a5@corp.example", "email_verified": True})
    sign_in(
        client, "other", {"sub": "a5-other", "email": "a5@corp.example", "email_verified": True}, issuer=GOOGLE_ISSUER
    )

    rows = await directory(store)
    assert [k for k in rows if k.startswith("a5@")] == ["a5@corp.example"], "two issuers, two subjects, one account"


# =================================================================================================
# B. email_verified type coercion — the claim is the whole security boundary
# =================================================================================================


@pytest.mark.parametrize(
    ("tag", "claim", "should_adopt"),
    [
        ("bool-true", True, True),
        ("bool-false", False, False),
        ("str-true", "true", True),
        ("str-false", "false", False),  # bool("false") is True in Python: the coercion trap
        ("str-false-caps", "False", False),
        ("str-empty", "", False),
        ("int-one", 1, True),
        ("int-zero", 0, False),
        ("str-zero", "0", False),
        ("absent", None, False),
        ("empty-list", [], False),
        ("str-yes", "yes", False),  # unspecified value: unanticipated reads as unverified
        ("str-no", "no", False),
    ],
)
@pytest.mark.asyncio
async def test_b1_email_verified_coercion_matrix(client, store, tag, claim, should_adopt):
    """Every shape an issuer might send for `email_verified`, and whether it may claim a grant.

    The dangerous direction is a falsey *meaning* arriving as a truthy *value* — `"false"`, `"0"`,
    `"no"` — because `bool()` on a non-empty string is `True`. `None` here stands for the claim
    being absent from userinfo entirely.
    """
    address = f"b1-{tag}@corp.example"
    grant = await store.create_pending_user(email=address, name="X", roles=["admin"])
    assert grant is not None, f"fixture collision on {address}"

    claims = {"sub": f"b1-{tag}", "email": address}
    if claim is not None:
        claims["email_verified"] = claim
    sign_in(client, "corp", claims)

    rows = await directory(store)
    claimed = rows[address].get("pending") is not True
    assert claimed is should_adopt, (
        f"email_verified={claim!r} should {'claim' if should_adopt else 'NOT claim'} the grant"
    )
    # The roles ride the same row either way; what changes is whether the account is live.
    assert rows[address]["roles"] == ["admin"]


# =================================================================================================
# C. Identity is `sub`; email is only the matching hook
# =================================================================================================


@pytest.mark.asyncio
async def test_c1_a_different_address_does_not_touch_the_grant(client, store):
    grant = await store.create_pending_user(email="gina@corp.example", name="Gina", roles=["admin"])

    sign_in(client, "corp", {"sub": "g-1", "email": "someone-else@corp.example", "email_verified": True})

    rows = await directory(store)
    assert rows["someone-else@corp.example"]["roles"] == [], "a different address gets its own account"
    assert rows[grant["email"]]["pending"] is True, "and Gina's grant is untouched"


@pytest.mark.asyncio
async def test_c2_a_linked_identity_survives_the_address_changing(client, store):
    """A person whose address changes at the IdP keeps the account they had.

    The identity is looked up first, so the linked `(corp, h-1)` row still points at the original
    account and the rename does not fork it. Under ADR 0071 the account also *records* the new
    address, so it is listed under the address the person actually uses now — and the abandoned
    one stays theirs rather than becoming free for the next holder.
    """
    sign_in(client, "corp", {"sub": "h-1", "email": "c2-old@corp.example", "email_verified": True})
    first = await store.account_for_address("c2-old@corp.example")
    sign_in(client, "corp", {"sub": "h-1", "email": "c2-new@corp.example", "email_verified": True})

    rows = await directory(store)
    mine = {address: row for address, row in rows.items() if address.startswith("c2-")}
    assert list(mine) == ["c2-new@corp.example"], f"one account, not one per address: {list(mine)}"
    assert mine["c2-new@corp.example"]["user_id"] == first, "the same account throughout"
    # The old address did not become free — it still names this account, superseded.
    assert await store.account_for_address("c2-old@corp.example") is None, "no longer resolves"


@pytest.mark.parametrize(
    ("tag", "signed_in_as"),
    [
        ("upper", "C3-Upper@Corp.Example"),
        ("space", "  c3-space@corp.example  "),
        ("shout", "C3-SHOUT@CORP.EXAMPLE"),
    ],
)
@pytest.mark.asyncio
async def test_c3_grant_matching_normalizes_case_and_whitespace(client, store, tag, signed_in_as):
    """The operator types an address; the IdP asserts one. Case and surrounding whitespace must not
    decide whether a grant is found — that would be a grant that silently never applies."""
    grant = await store.create_pending_user(email=f"c3-{tag}@corp.example", name="C", roles=["admin"])
    assert grant is not None

    sign_in(client, "corp", {"sub": f"norm-{tag}", "email": signed_in_as, "email_verified": True})

    rows = await directory(store)
    assert rows[grant["email"]].get("pending") is not True, f"{signed_in_as!r} should match the grant"
    assert rows[grant["email"]]["roles"] == ["admin"]


@pytest.mark.asyncio
async def test_c4_a_homoglyph_domain_is_a_different_address(client, store):
    """`corp.exampIe` (capital i) is not `corp.example`. Matching must be exact after normalization,
    never fuzzy — a lookalike domain is exactly how a grant would be stolen if it were."""
    grant = await store.create_pending_user(email="c4-carol@corp.example", name="C", roles=["admin"])

    sign_in(client, "corp", {"sub": "homo-1", "email": "c4-carol@corp.exampIe", "email_verified": True})

    rows = await directory(store)
    assert rows[grant["email"]]["pending"] is True, "a lookalike domain must not claim the grant"
    assert rows["c4-carol@corp.exampie"]["roles"] == [], "it gets its own, roleless account"


# =================================================================================================
# D. Provider isolation — no account merging by email
# =================================================================================================


@pytest.mark.asyncio
async def test_d1_any_provider_that_verifies_the_address_claims_the_grant(client, store):
    """The inversion (retired record 0069; current contract: ADR 0237 superseding ADR 0048's `(address,
    provider)` pairing).

    A grant names a person, and any issuer that verifies the address proves that person — so an
    operator no longer has to predict which provider they will use. What still protects the grant
    is verification, which `test_a2` pins.
    """
    grant = await store.create_pending_user(email="ivy@corp.example", name="Ivy", roles=["admin"])

    sign_in(client, "other", {"sub": "i-1", "email": "ivy@corp.example", "email_verified": True}, issuer=GOOGLE_ISSUER)

    rows = await directory(store)
    assert rows[grant["email"]].get("pending") is not True, "claimed by the other issuer"
    assert rows["ivy@corp.example"]["roles"] == ["admin"]
    assert [k for k in rows if "ivy" in k] == ["ivy@corp.example"], "one row, not one per issuer"


@pytest.mark.asyncio
async def test_d2_one_address_is_one_grant(client, store):
    """There is no second grant to write: the address is the key."""
    first = await store.create_pending_user(email="jo@corp.example", name="Jo", roles=["admin"])
    assert first is not None

    assert await store.create_pending_user(email="jo@corp.example", name="Jo", roles=[]) is None


@pytest.mark.asyncio
async def test_e1_a_duplicate_grant_is_refused_not_duplicated(store):
    first = await store.create_pending_user(email="kim@corp.example", name="Kim", roles=["admin"])
    second = await store.create_pending_user(email="kim@corp.example", name="Kim", roles=[])
    assert first is not None
    assert second is None, "a second grant for the same (address, provider) must be refused"
    rows = await directory(store)
    mine = [uid for uid, row in rows.items() if row.get("email") == "kim@corp.example"]
    assert mine == [first["email"]], f"one grant for this address, got {mine}"


@pytest.mark.asyncio
async def test_e2_a_grant_for_an_address_already_signed_in_is_refused(client, store):
    sign_in(client, "corp", {"sub": "l-1", "email": "lee@corp.example", "email_verified": True})
    refused = await store.create_pending_user(email="lee@corp.example", name="Lee", roles=["admin"])
    assert refused is None, "edit the person where they are rather than shadowing them with a grant"


@pytest.mark.asyncio
async def test_e3_an_empty_role_grant_adopts_cleanly(client, store):
    grant = await store.create_pending_user(email="mo@corp.example", name="Mo", roles=[])
    sign_in(client, "corp", {"sub": "m-1", "email": "mo@corp.example", "email_verified": True})
    rows = await directory(store)
    assert rows[grant["email"]].get("pending") is not True
    assert rows[grant["email"]]["roles"] == []


@pytest.mark.asyncio
async def test_e4_deleting_an_adopted_user_does_not_resurrect_the_grant(client, store):
    await store.create_pending_user(email="ned@corp.example", name="Ned", roles=["admin"])
    sign_in(client, "corp", {"sub": "n-1", "email": "ned@corp.example", "email_verified": True})
    # There is no delete on this store — an operator *disables* a row (it keeps replicating and
    # keeps its audit trail). What matters here is that revoking access does not resurrect the
    # grant, leaving a second way in that nobody is looking at.
    ned = await store.account_for_address("ned@corp.example")
    await store.update_user_access(ned, roles=[], disabled=True)

    rows = await directory(store)
    assert rows["ned@corp.example"]["disabled"] is True
    assert rows["ned@corp.example"]["roles"] == []
    assert rows["ned@corp.example"].get("pending") is not True, (
        "the grant was claimed; disabling the account does not make it pending again"
    )

    # And the address is not re-grantable while its row exists: edit the person where they are.
    again = await store.create_pending_user(email="ned@corp.example", name="Ned", roles=["admin"])
    assert again is None


@pytest.mark.asyncio
async def test_e5_concurrent_first_sign_ins_land_on_one_account(store, db_conn):
    """Two racing first sign-ins for one address, from two different subjects at one issuer.

    Whatever the interleaving, exactly one claims the grant and the other is refused — the grant is
    one account for one identity, and once claimed its address joins nobody else (ADR 0237). There
    is no "half-claimed" state to reach, because the grant row *is* the account row and both writers
    key on it.
    """
    grant = await store.create_pending_user(email="olga@corp.example", name="Olga", roles=["admin"])

    async def arrive(subject: str) -> str:
        return await store.upsert_user(
            email="olga@corp.example",
            name="Olga",
            picture=None,
            hd=None,
            provider="corp",
            tenant_key="corp",
            email_verified=True,
            subject=subject,
        )

    landed = await asyncio.gather(arrive("o-1"), arrive("o-2"), return_exceptions=True)

    claimed = [r for r in landed if not isinstance(r, BaseException)]
    refused = [r for r in landed if isinstance(r, BaseException)]
    assert len(claimed) == 1 and claimed[0].user_id == grant["user_id"], "one racer claims the grant"
    assert len(refused) == 1 and isinstance(refused[0], AccountLinkRequired), "the other must be linked"
    rows = await directory(store)
    assert rows[grant["email"]].get("pending") is not True, "the grant is claimed"
    assert rows[grant["email"]]["roles"] == ["admin"], "held once, by the one row"
    assert [k for k in rows if "olga" in k] == ["olga@corp.example"], "never a second row"


# =================================================================================================
# F. Security — a hostile user and a partially hostile IdP
# =================================================================================================


@pytest.mark.asyncio
async def test_f4_plaintext_endpoints_from_discovery_are_refused(client):
    """A token and an access token travel over these. HTTPS discovery does not license an http
    endpoint inside the document."""
    for field in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        with respx.mock:
            respx.get(DISCOVERY).mock(
                return_value=httpx.Response(200, json=_document(**{field: "http://id.corp.example/x"}))
            )
            provider = corp()
            with pytest.raises(OidcDiscoveryError, match="not https"):
                await provider.endpoints()


def test_f8_grant_creation_is_launcher_only(client, launcher):
    """The route that mints roles must not be reachable by the people it grants roles over."""
    body = {"provider": "corp", "email": "attacker@corp.example", "name": "A", "roles": ["admin"]}

    assert client.post("/api/auth/admin/users", json=body).status_code == 401  # noqa: PLR2004
    assert (
        client.post("/api/auth/admin/users", json=body, headers={"x-ragbits-launcher": "made-up"}).status_code == 401  # noqa: PLR2004
    )
    # A token for a *different* scope is not a token for this one.
    assert (
        client.post("/api/auth/admin/users", json=body, headers=launcher.headers("read")).status_code == 401  # noqa: PLR2004
    )
    assert client.post("/api/auth/admin/users", json=body, headers=launcher.headers(SCOPE_ADMIN)).status_code == 201  # noqa: PLR2004


def test_f9_a_signed_in_user_cannot_grant_themselves_roles(client, launcher):
    """Privilege escalation: an ordinary session, however valid, is not a launcher token."""
    sign_in(client, "corp", {"sub": "esc-1", "email": "esc@corp.example", "email_verified": True})
    assert client.get("/test/principal").status_code == 200
    escalation = client.post(
        "/api/auth/admin/users",
        json={"provider": "corp", "email": "esc@corp.example", "name": "E", "roles": ["admin"]},
    )
    assert escalation.status_code == 401  # noqa: PLR2004


def test_f10_an_undeclared_role_is_refused_at_the_boundary(client, launcher):
    """A grant may only carry roles the project declared, or the vocabulary means nothing."""
    response = client.post(
        "/api/auth/admin/users",
        json={"provider": "corp", "email": "role@corp.example", "name": "R", "roles": ["superuser"]},
        headers=launcher.headers(SCOPE_ADMIN),
    )
    assert response.status_code == 422  # noqa: PLR2004
    assert "superuser" in response.json()["detail"]


def test_f11_a_grant_against_an_unserved_provider_is_refused(client, launcher):
    """A grant nothing can ever adopt is a row that quietly never applies."""
    response = client.post(
        "/api/auth/admin/users",
        json={"provider": "not-served", "email": "x@corp.example", "name": "X", "roles": []},
        headers=launcher.headers(SCOPE_ADMIN),
    )
    assert response.status_code == 422  # noqa: PLR2004


@pytest.mark.asyncio
async def test_f13_roles_and_the_disabled_bit_are_re_read_per_request(client, store):
    """A session must not carry a stale copy of access: disabling someone has to land on their next
    request, not whenever their cookie happens to expire."""
    sign_in(client, "corp", {"sub": "rev-1", "email": "rev@corp.example", "email_verified": True})
    assert client.get("/test/principal").status_code == 200  # noqa: PLR2004

    revoked = await store.account_for_address("rev@corp.example")
    await store.update_user_access(revoked, roles=[], disabled=True)
    assert client.get("/test/principal").status_code == 403, "revocation must take effect immediately"  # noqa: PLR2004


@pytest.mark.asyncio
async def test_f14_a_disabled_account_is_refused_at_the_redirect_door(client, store):
    """The two doors agree: the local password backend refuses a disabled account before minting a
    session, and so does the redirect one.

    Never a bypass — `test_f13` shows every later request re-reads the bit — but a sign-in that
    still writes a session row for someone an operator switched off leaves rows behind that a
    later re-enable turns silently back into live logins.
    """
    sign_in(client, "corp", {"sub": "off-1", "email": "off@corp.example", "email_verified": True})
    account = await store.account_for_address("off@corp.example")
    await store.update_user_access(account, roles=[], disabled=True)
    client.headers.pop("x-ragbits-user-token", None)

    refused = sign_in(client, "corp", {"sub": "off-1", "email": "off@corp.example", "email_verified": True})
    assert refused.status_code == 401  # noqa: PLR2004
    assert client.get("/test/principal").status_code == 401, "no session was minted"  # noqa: PLR2004


def _forged(client, *, key=None, kid=signing_issuer.KID, audience="corp-client", issuer=ISSUER, **claims):
    """Run a whole flow whose token endpoint answers with the token an attacker would mint.

    One helper for the F15-F21 series, because the only thing that differs between them is *which*
    of §3.1.3.7's checks the token is built to fail, and a copy of the round trip in each would bury
    that difference in scaffolding.
    """
    identity = {"sub": "forged-1", "email": "forged@corp.example", "email_verified": True}
    with respx.mock:
        mock_idp(identity)
        started = client.get("/api/auth/authorize/corp").json()
        nonce = nonce_of(started["authorize_url"])
        mock_token(
            identity,
            nonce=nonce,
            id_token=signing_issuer.id_token(
                issuer=issuer,
                audience=audience,
                nonce=claims.pop("nonce", nonce),
                claims=identity,
                key=key,
                kid=kid,
                **claims,
            ),
        )
        return client.get(
            "/api/auth/callback/corp",
            params={"code": "the-code", "state": started["state"]},
            follow_redirects=False,
        )


# =================================================================================================
# G. Resilience — fail closed, never open
# =================================================================================================


# =================================================================================================
# H. PKCE (RFC 7636) — an intercepted authorization code must be useless to whoever took it
# =================================================================================================


@pytest.fixture(autouse=True)
def launcher_application_identity(application_launcher):
    return application_launcher
