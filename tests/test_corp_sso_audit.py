"""Adversarial audit of the corp (generic OIDC) sign-in path and the grants it adopts.

The feature under test, stated as the model these tests hold it to:

**The grant state machine** (ADR 0069). An operator writes a grant against an *address* before its
owner has ever signed in. It is `pending`, carries roles, and is the very row that address will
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

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from rb2.auth import AuthSessionStore, OidcSignInProvider, PasswordSignInProvider, auth
from rb2.auth.oidc import OidcDiscoveryError
from rb2.web import extension as web_extension
from rb2.serve.app import build_fastapi_app
from rb2.serve.launcher import SCOPE_ADMIN

ISSUER = "https://id.corp.example"
DISCOVERY = f"{ISSUER}/.well-known/openid-configuration"
AUTHORIZE = f"{ISSUER}/authorize"
TOKEN = f"{ISSUER}/oauth/token"
USERINFO = f"{ISSUER}/userinfo"

GOOGLE_ISSUER = "https://id.other.example"
GOOGLE_DISCOVERY = f"{GOOGLE_ISSUER}/.well-known/openid-configuration"


def _document(issuer: str = ISSUER, **overrides) -> dict:
    return {
        "issuer": issuer,
        "authorization_endpoint": f"{issuer}/authorize",
        "token_endpoint": f"{issuer}/oauth/token",
        "userinfo_endpoint": f"{issuer}/userinfo",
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
            "web": web_extension(),
        },
    )
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def store(db_conn):
    return AuthSessionStore(db_conn)


def mock_idp(claims: dict, *, issuer: str = ISSUER, token_status: int = 200) -> None:
    """A cooperative IdP serving `claims` from userinfo. Call inside a `respx.mock` block."""
    base = issuer
    respx.get(f"{base}/.well-known/openid-configuration").mock(return_value=httpx.Response(200, json=_document(issuer)))
    respx.post(f"{base}/oauth/token").mock(
        return_value=httpx.Response(token_status, json={"access_token": "at-1", "token_type": "Bearer"})
    )
    respx.get(f"{base}/userinfo").mock(return_value=httpx.Response(200, json=claims))


def sign_in(client: TestClient, provider: str, claims: dict, *, issuer: str = ISSUER):
    """One full browser round trip: authorize -> issuer -> callback. Returns the callback response."""
    with respx.mock:
        mock_idp(claims, issuer=issuer)
        started = client.get(f"/api/auth/authorize/{provider}").json()
        return client.get(
            f"/api/auth/callback/{provider}",
            params={"code": "the-code", "state": started["state"]},
            follow_redirects=False,
        )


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
    """The grant row *is* the account row now (ADR 0069), so claiming it is clearing `pending`."""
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
    """The requirement ADR 0069 exists for: one person, one row, several ways in."""
    sign_in(client, "corp", {"sub": "a5-corp", "email": "a5@corp.example", "email_verified": True})
    sign_in(
        client, "other", {"sub": "a5-other", "email": "a5@corp.example", "email_verified": True}, issuer=GOOGLE_ISSUER
    )

    rows = await directory(store)
    assert [k for k in rows if "a5@" in k] == ["a5@corp.example"], "two issuers, two subjects, one account"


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
    """The inversion (ADR 0069 superseding ADR 0048's `(address, provider)` pairing).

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

    Whatever the interleaving, both resolve to the same account row and the grant's roles are held
    once — there is no "half-claimed" state to reach, because the grant row *is* the account row and
    both writers key on it.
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

    landed = await asyncio.gather(arrive("o-1"), arrive("o-2"))

    assert len({r.user_id for r in landed}) == 1, "both racers resolve to the one account"
    rows = await directory(store)
    assert rows[grant["email"]].get("pending") is not True, "the grant is claimed"
    assert rows[grant["email"]]["roles"] == ["admin"], "held once, by the one row"
    assert [k for k in rows if "olga" in k] == ["olga@corp.example"], "never a second row"


# =================================================================================================
# F. Security — a hostile user and a partially hostile IdP
# =================================================================================================


@pytest.mark.asyncio
async def test_f1_discovery_issuer_mismatch_is_rejected(client):
    """The document's own issuer must be the one configured — the check that makes the endpoints in
    it trustworthy at all."""
    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=_document(issuer="https://evil.example")))
        assert client.get("/api/auth/authorize/corp").status_code == 502  # noqa: PLR2004


@pytest.mark.asyncio
async def test_f2_a_trailing_slash_is_the_same_issuer_a_path_is_not(client):
    """Trailing slash: the same issuer, and refusing it would be a false negative. A different
    *path* is a different issuer and must be refused."""
    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=_document(issuer=f"{ISSUER}/")))
        assert client.get("/api/auth/authorize/corp").status_code == 200  # noqa: PLR2004

    provider = corp()
    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=_document(issuer=f"{ISSUER}/tenant-2")))
        with pytest.raises(OidcDiscoveryError, match="issuer mismatch"):
            await provider.endpoints()


@pytest.mark.asyncio
async def test_f3_a_redirecting_discovery_endpoint_cannot_smuggle_another_issuer(client):
    """Following a redirect must not change which issuer we end up trusting: the document that
    finally answers still has to name the configured issuer."""
    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(302, headers={"location": f"{GOOGLE_ISSUER}/meta"}))
        respx.get(f"{GOOGLE_ISSUER}/meta").mock(return_value=httpx.Response(200, json=_document(issuer=GOOGLE_ISSUER)))
        assert client.get("/api/auth/authorize/corp").status_code == 502  # noqa: PLR2004


@pytest.mark.asyncio
async def test_f4_plaintext_endpoints_from_discovery_are_refused(client):
    """A token and an access token travel over these. HTTPS discovery does not license an http
    endpoint inside the document."""
    for field in ("authorization_endpoint", "token_endpoint", "userinfo_endpoint"):
        with respx.mock:
            respx.get(DISCOVERY).mock(
                return_value=httpx.Response(200, json=_document(**{field: "http://id.corp.example/x"}))
            )
            provider = corp()
            with pytest.raises(OidcDiscoveryError, match="not https"):
                await provider.endpoints()


def test_f5_the_callback_requires_the_state_the_router_minted(client):
    """CSRF: a callback carrying a code but no state this server issued is refused outright."""
    with respx.mock:
        mock_idp({"sub": "x", "email": "x@corp.example", "email_verified": True})
        forged = client.get(
            "/api/auth/callback/corp", params={"code": "stolen", "state": "never-minted"}, follow_redirects=False
        )
    assert forged.status_code == 400  # noqa: PLR2004


def test_f6_a_state_is_single_use(client):
    """Replaying a callback must not mint a second session from one authorization."""
    with respx.mock:
        mock_idp({"sub": "replay-1", "email": "r@corp.example", "email_verified": True})
        started = client.get("/api/auth/authorize/corp").json()
        params = {"code": "the-code", "state": started["state"]}
        first = client.get("/api/auth/callback/corp", params=params, follow_redirects=False)
        second = client.get("/api/auth/callback/corp", params=params, follow_redirects=False)
    assert first.status_code == 302  # noqa: PLR2004
    assert second.status_code == 400, "a consumed state must not be accepted again"  # noqa: PLR2004


def test_f7_return_to_cannot_become_an_open_redirect(client):
    """`return_to` is attacker-controllable on the authorize call and is echoed by the callback."""
    with respx.mock:
        mock_idp({"sub": "redir-1", "email": "rd@corp.example", "email_verified": True})
        started = client.get("/api/auth/authorize/corp", params={"return_to": "https://evil.example/steal"}).json()
        landed = client.get(
            "/api/auth/callback/corp",
            params={"code": "the-code", "state": started["state"]},
            follow_redirects=False,
        )
    assert landed.status_code == 302  # noqa: PLR2004
    assert "evil.example" not in landed.headers["location"], "an unrecognized origin must be dropped, not honoured"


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
    with respx.mock:
        mock_idp({"sub": "esc-1", "email": "esc@corp.example", "email_verified": True})
        started = client.get("/api/auth/authorize/corp").json()
        client.get(
            "/api/auth/callback/corp",
            params={"code": "the-code", "state": started["state"]},
            follow_redirects=False,
        )
    # The client now carries the session cookie.
    assert client.get("/api/auth/user").status_code == 200  # noqa: PLR2004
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
async def test_f12_the_client_secret_never_reaches_a_log_or_a_response(client, caplog):
    """A token endpoint that echoes the request back is the realistic leak: the body carries the
    client_secret, and an error path that logs it verbatim publishes it."""
    caplog.set_level("DEBUG")
    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=_document()))
        # A hostile/broken issuer replying with the request it received.
        respx.post(TOKEN).mock(
            return_value=httpx.Response(
                400,
                text="error: client_id=corp-client&client_secret=corp-secret&code=the-code&grant_type=x",
            )
        )
        started = client.get("/api/auth/authorize/corp").json()
        failed = client.get(
            "/api/auth/callback/corp",
            params={"code": "the-code", "state": started["state"]},
            follow_redirects=False,
        )
    assert failed.status_code == 400  # noqa: PLR2004
    assert "corp-secret" not in failed.text, "the secret must not reach the client"
    assert "corp-secret" not in caplog.text, "the secret must not reach the log"


@pytest.mark.asyncio
async def test_f13_roles_and_the_disabled_bit_are_re_read_per_request(client, store):
    """A session must not carry a stale copy of access: disabling someone has to land on their next
    request, not whenever their cookie happens to expire."""
    sign_in(client, "corp", {"sub": "rev-1", "email": "rev@corp.example", "email_verified": True})
    assert client.get("/api/auth/user").status_code == 200  # noqa: PLR2004

    revoked = await store.account_for_address("rev@corp.example")
    await store.update_user_access(revoked, roles=[], disabled=True)
    assert client.get("/api/auth/user").status_code == 403, "revocation must take effect immediately"  # noqa: PLR2004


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
    client.cookies.clear()

    refused = sign_in(client, "corp", {"sub": "off-1", "email": "off@corp.example", "email_verified": True})
    assert refused.status_code == 401  # noqa: PLR2004
    assert client.get("/api/auth/user").status_code == 401, "no session was minted"  # noqa: PLR2004


# =================================================================================================
# G. Resilience — fail closed, never open
# =================================================================================================


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"issuer": ISSUER}),  # no endpoints
        httpx.Response(200, json=["a list"]),
        httpx.Response(204),
    ],
)
def test_g1_a_broken_discovery_document_denies_sign_in(client, response):
    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=response)
        assert client.get("/api/auth/authorize/corp").status_code == 502  # noqa: PLR2004


@pytest.mark.parametrize("failure", [httpx.ConnectError("down"), httpx.ReadTimeout("slow")])
def test_g2_an_unreachable_or_slow_issuer_denies_sign_in(client, failure):
    with respx.mock:
        respx.get(DISCOVERY).mock(side_effect=failure)
        assert client.get("/api/auth/authorize/corp").status_code == 502  # noqa: PLR2004


def test_g3_a_userinfo_failure_is_a_401_not_a_session(client):
    """The token bought nothing. No row, no cookie."""
    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=_document()))
        respx.post(TOKEN).mock(return_value=httpx.Response(200, json={"access_token": "at-1"}))
        respx.get(USERINFO).mock(side_effect=httpx.ReadTimeout("slow"))
        started = client.get("/api/auth/authorize/corp").json()
        response = client.get(
            "/api/auth/callback/corp",
            params={"code": "the-code", "state": started["state"]},
            follow_redirects=False,
        )
    assert response.status_code == 401  # noqa: PLR2004
    assert "session_id" not in response.cookies


def test_g4_userinfo_without_a_subject_is_refused(client):
    """`sub` is the identity. Without it there is nothing to key a row on, and falling back to the
    address would key it on something the user can change."""
    with respx.mock:
        mock_idp({"email": "nosub@corp.example", "email_verified": True})
        started = client.get("/api/auth/authorize/corp").json()
        response = client.get(
            "/api/auth/callback/corp",
            params={"code": "the-code", "state": started["state"]},
            follow_redirects=False,
        )
    assert response.status_code == 401  # noqa: PLR2004


def test_g5_a_token_response_without_an_access_token_is_an_exchange_failure(client):
    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=_document()))
        respx.post(TOKEN).mock(return_value=httpx.Response(200, json={"token_type": "Bearer"}))
        started = client.get("/api/auth/authorize/corp").json()
        response = client.get(
            "/api/auth/callback/corp",
            params={"code": "the-code", "state": started["state"]},
            follow_redirects=False,
        )
    assert response.status_code == 400  # noqa: PLR2004


# =================================================================================================
# H. PKCE (RFC 7636) — an intercepted authorization code must be useless to whoever took it
# =================================================================================================


def _pkce_of(url: str) -> dict[str, str]:
    import urllib.parse

    query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    return {k: v[0] for k, v in query.items()}


def test_h1_the_authorize_url_carries_an_s256_challenge_never_the_verifier(client):
    """`plain` would put the verifier in the URL, which is the thing PKCE exists to keep out of it."""
    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=_document()))
        started = client.get("/api/auth/authorize/corp").json()
    params = _pkce_of(started["authorize_url"])
    assert params["code_challenge_method"] == "S256"
    assert params["code_challenge"], "a challenge must be present"
    assert "code_verifier" not in params, "the verifier must never reach the browser"
    assert "=" not in params["code_challenge"], "base64url, unpadded (RFC 7636 §4.2)"


def test_h2_the_verifier_presented_matches_the_challenge_sent(client):
    """The pair has to actually correspond, or PKCE is decoration: S256(verifier) == challenge."""
    import base64
    import hashlib

    seen: dict[str, str] = {}

    def capture(request: httpx.Request) -> httpx.Response:
        body = dict(pair.split("=", 1) for pair in request.content.decode().split("&"))
        seen.update(body)
        return httpx.Response(200, json={"access_token": "at-1"})

    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=_document()))
        respx.post(TOKEN).mock(side_effect=capture)
        respx.get(USERINFO).mock(
            return_value=httpx.Response(200, json={"sub": "pkce-1", "email": "p@corp.example", "email_verified": True})
        )
        started = client.get("/api/auth/authorize/corp").json()
        challenge = _pkce_of(started["authorize_url"])["code_challenge"]
        client.get(
            "/api/auth/callback/corp",
            params={"code": "the-code", "state": started["state"]},
            follow_redirects=False,
        )

    verifier = seen["code_verifier"]
    recomputed = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert recomputed == challenge, "the token exchange must present the verifier for the challenge sent"


def test_h3_each_sign_in_gets_a_fresh_verifier(client):
    """A reused verifier would let one intercepted code be replayed against the next flow."""
    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=_document()))
        first = _pkce_of(client.get("/api/auth/authorize/corp").json()["authorize_url"])["code_challenge"]
        second = _pkce_of(client.get("/api/auth/authorize/corp").json()["authorize_url"])["code_challenge"]
    assert first != second


def test_h4_an_issuer_offering_only_plain_is_given_no_pkce(client):
    """`plain` is worse than nothing: it puts the verifier in the URL while looking like PKCE."""
    with respx.mock:
        respx.get(DISCOVERY).mock(
            return_value=httpx.Response(200, json=_document(code_challenge_methods_supported=["plain"]))
        )
        started = client.get("/api/auth/authorize/corp").json()
    params = _pkce_of(started["authorize_url"])
    assert "code_challenge" not in params
    assert "code_challenge_method" not in params


def test_h5_an_issuer_advertising_s256_gets_pkce(client):
    with respx.mock:
        respx.get(DISCOVERY).mock(
            return_value=httpx.Response(200, json=_document(code_challenge_methods_supported=["S256", "plain"]))
        )
        started = client.get("/api/auth/authorize/corp").json()
    assert _pkce_of(started["authorize_url"])["code_challenge_method"] == "S256"


def test_h6_a_verifier_is_only_presented_when_a_challenge_was_sent(client):
    """An issuer that got no challenge must not be handed a verifier — that is a token request it
    is entitled to refuse, and it would break sign-in against a `plain`-only issuer."""
    seen: dict[str, str] = {}

    def capture(request: httpx.Request) -> httpx.Response:
        seen.update(dict(pair.split("=", 1) for pair in request.content.decode().split("&")))
        return httpx.Response(200, json={"access_token": "at-1"})

    with respx.mock:
        respx.get(DISCOVERY).mock(
            return_value=httpx.Response(200, json=_document(code_challenge_methods_supported=["plain"]))
        )
        respx.post(TOKEN).mock(side_effect=capture)
        respx.get(USERINFO).mock(
            return_value=httpx.Response(200, json={"sub": "h6-1", "email": "h6@corp.example", "email_verified": True})
        )
        started = client.get("/api/auth/authorize/corp").json()
        client.get(
            "/api/auth/callback/corp",
            params={"code": "the-code", "state": started["state"]},
            follow_redirects=False,
        )
    assert "code_verifier" not in seen


def test_h7_the_verifier_never_leaves_the_server_via_the_callback(client):
    """The stolen-code scenario: an attacker holding the code and the state still cannot produce the
    verifier, because it was never sent anywhere it could be observed."""
    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=_document()))
        started = client.get("/api/auth/authorize/corp").json()
    assert "code_verifier" not in started, "the authorize response body carries only state + URL"
    assert "code_verifier" not in started["authorize_url"]
