"""Task 0112 — the local username/password auth provider.

Covers the three layers the provider actually spans: the ``auth/credentials`` table (the hash never
reaching a profile read), the login/change/set routes, and the end-to-end result — that a locally
signed-in browser reaches a protected route through the same ``get_principal`` an OAuth2 session
does, on a server with no Google client configured at all.

Argon2 is deliberately slow, so this module keeps the number of real hashes small: fixtures
provision one account and tests reuse it wherever the password itself is not what is under test.
"""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from conftest import SIGN_IN_ENV
from fastapi.testclient import TestClient
from launcher_credential import Launcher
from rb2.serve.app import build_fastapi_app
from rb2.auth.oidc import OidcDiscoveryError
from rb2.auth import AuthConfig, GoogleOAuth2Provider, auth
from rb2.auth.credentials import (
    MIN_PASSWORD_LENGTH,
    InvalidCredentialError,
    hash_password,
    user_id_for,
    validate_username,
    verify_password,
)
from rb2.auth.password import LoginAccepted, LoginRefused, PasswordAuthenticationBackend
from rb2.serve.identity import Absent, IdentityContribution, IdentityOutcome
from ragbits_auth.router import AdminUserResponse
from rb2.auth.session_store import AuthSessionStore
from rb2.auth.tables import CREDENTIALS, USERS, USERS_BY_EMAIL
from rb2.auth.throttle import LoginThrottle, LoginThrottles

PASSWORD = "correct-horse-battery-staple"


@pytest.fixture
def local_user(db_conn):
    """A provisioned local account, torn down by id afterwards.

    ``auth/*`` is the deliberate tenant-exception namespace, so nothing sweeps these rows for us
    (see ``rb2.auth.tables``) — the same reason the sibling auth suite cleans up by hand.
    """
    username = "u" + uuid.uuid4().hex[:10]
    user_id = user_id_for(username)
    store = AuthSessionStore(db_conn)
    asyncio.run(
        store.set_password(
            user_id,
            username=username,
            password_hash=asyncio.run(hash_password(PASSWORD)),
            must_change_password=False,
        )
    )
    try:
        yield username
    finally:
        with db_conn.write_sync("auth") as txn:
            txn.delete(CREDENTIALS, (user_id,))
            txn.delete(USERS, (user_id,))
            txn.delete(USERS_BY_EMAIL, ("", user_id))


@pytest.fixture
def password_client(monkeypatch, tenant, db_conn):
    """An app with the local provider on and **no Google client** — the deployment this task exists
    for. Also the regression guard for `SessionCookieProvider`: it used to resolve sessions through
    the OAuth2 backend, so with `auth_config` unset every valid local session was rejected."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("LOCAL_PASSWORD_AUTH", "1")
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    # A developer's local .env must not quietly configure Google here — the whole point of this
    # fixture is the deployment that has no IdP (the same trap `test_serve_auth.app_client` names).
    for var in SIGN_IN_ENV:
        monkeypatch.delenv(var, raising=False)
    app = build_fastapi_app(adapters={}, db=db_conn)
    with TestClient(app) as client:
        yield client


@pytest.fixture
def no_password_client(monkeypatch, tenant, db_conn):
    """The same app with the provider **not** asked for — `LOCAL_PASSWORD_AUTH` unset."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.delenv("LOCAL_PASSWORD_AUTH", raising=False)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    for var in SIGN_IN_ENV:
        monkeypatch.delenv(var, raising=False)
    app = build_fastapi_app(adapters={}, db=db_conn)
    with TestClient(app) as client:
        yield client


# --- credential rules ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw", ["Alice", " alice ", "ALICE"])
def test_usernames_normalize_to_one_account(raw):
    assert validate_username(raw) == "alice"


@pytest.mark.parametrize("raw", ["ab", "1alice", "-alice", "has space", "a" * 65, "", "al!ce"])
def test_malformed_usernames_are_refused(raw):
    with pytest.raises(InvalidCredentialError):
        validate_username(raw)


def test_a_local_username_can_never_spell_an_oauth2_user_id():
    """The underscore ban is the whole guard: `google_<sub>` is unreachable from this id space, so
    no set-password call can staple a local credential onto a Google identity."""
    with pytest.raises(InvalidCredentialError):
        validate_username("google_1234567890")


def test_hash_verifies_and_rejects():
    digest = asyncio.run(hash_password(PASSWORD))
    assert digest != PASSWORD
    assert asyncio.run(verify_password(digest, PASSWORD))[0] is True
    assert asyncio.run(verify_password(digest, PASSWORD + "x"))[0] is False


def test_an_unparseable_stored_hash_is_a_mismatch_not_a_crash():
    """A truncated row must fail the login, not 500 it."""
    assert asyncio.run(verify_password("$argon2id$totally-not-a-hash", PASSWORD)) == (False, None)


# --- storage ------------------------------------------------------------------------------------


def test_the_hash_never_appears_in_a_profile_read(db_conn, local_user):
    """The reason `credentials` is its own table: `list_users` is relayed to a browser."""
    user_id = user_id_for(local_user)
    users, _ = asyncio.run(AuthSessionStore(db_conn).list_users())
    row = next(user for user in users if user["user_id"] == user_id)
    assert "password_hash" not in row
    assert PASSWORD not in repr(row)
    assert row["provider"] == "password"


def test_setting_a_password_preserves_roles_and_disabled(db_conn, local_user):
    """An administrator resetting a password must not restore access they revoked."""
    store = AuthSessionStore(db_conn)
    user_id = user_id_for(local_user)
    asyncio.run(store.update_user_access(user_id, roles=["admin"], disabled=True))
    asyncio.run(
        store.set_password(
            user_id,
            username=local_user,
            password_hash=asyncio.run(hash_password("another-long-password")),
            must_change_password=True,
        )
    )
    roles, disabled = asyncio.run(store.get_user_access(user_id))
    assert roles == ["admin"]
    assert disabled is True


def test_a_rehash_does_not_clear_the_forced_change(db_conn, local_user):
    """Raising the cost factors must not let a user past the change screen they never satisfied."""
    store = AuthSessionStore(db_conn)
    user_id = user_id_for(local_user)
    asyncio.run(
        store.set_password(
            user_id,
            username=local_user,
            password_hash=asyncio.run(hash_password(PASSWORD)),
            must_change_password=True,
        )
    )
    assert asyncio.run(store.upgrade_password_hash(user_id, password_hash="$argon2id$stronger")) is True
    credential = asyncio.run(store.get_credential(user_id))
    assert credential is not None
    assert credential.must_change_password is True

    # A real change, by contrast, clears it.
    assert asyncio.run(store.replace_password(user_id, password_hash="$argon2id$chosen")) is True
    credential = asyncio.run(store.get_credential(user_id))
    assert credential is not None
    assert credential.must_change_password is False


def test_replacing_a_password_never_creates_an_account(db_conn):
    """The self-service path must not resurrect an account removed mid-request."""
    store = AuthSessionStore(db_conn)
    assert asyncio.run(store.replace_password("nobody-here", password_hash="$argon2id$x")) is False
    assert asyncio.run(store.get_credential("nobody-here")) is None


# --- throttling ---------------------------------------------------------------------------------


def test_the_window_closes_and_then_reopens():
    throttle = LoginThrottle(limit=3, window_seconds=60)
    for _ in range(3):
        throttle.record_failure("ada", now=100.0)
    assert throttle.blocked("ada", now=100.0) is True
    # Not a lockout: the window ages out on its own, no administrator needed.
    assert throttle.blocked("ada", now=161.0) is False


def test_a_success_clears_the_username_but_not_the_address():
    """A spray that lands one password must not reset the counter that was tracking it."""
    throttles = LoginThrottles(
        by_username=LoginThrottle(limit=3, window_seconds=60),
        by_address=LoginThrottle(limit=5, window_seconds=60),
    )
    for name in ("ada", "bob", "cy", "dee", "eve"):
        throttles.record_failure(username=name, address="10.0.0.1")
    throttles.record_success(username="fin", address="10.0.0.1")
    assert throttles.blocked(username="fin", address="10.0.0.1") is True


def test_expired_windows_are_evicted_rather_than_accumulating():
    """The counter map is keyed by attacker-supplied usernames — unbounded growth here is a leak
    reachable from an unauthenticated route."""
    throttle = LoginThrottle(limit=3, window_seconds=60)
    for index in range(50):
        throttle.record_failure(f"user-{index}", now=100.0)
    assert len(throttle._windows) == 50
    throttle.record_failure("late", now=1000.0)
    assert len(throttle._windows) == 1


# --- the backend --------------------------------------------------------------------------------


def test_an_accepted_login_writes_a_session_tagged_with_the_password_provider(db_conn, local_user):
    """`Session.provider` is what the self-service change route gates on, and what tells a local
    session apart from an OAuth2 one in every later read."""
    store = AuthSessionStore(db_conn)
    backend = PasswordAuthenticationBackend(store, LoginThrottles())
    outcome = asyncio.run(backend.authenticate(local_user.upper(), PASSWORD, address="10.0.0.1"))
    assert isinstance(outcome, LoginAccepted)
    assert outcome.user.user_id == user_id_for(local_user)
    assert outcome.must_change_password is False

    session = asyncio.run(store.get_session(outcome.session_id))
    assert session is not None
    assert session.provider == "password"
    assert session.oauth_token == ""
    assert session.user.metadata["tenant_key"] == user_id_for(local_user)
    asyncio.run(store.delete_session(outcome.session_id))


def test_login_refuses_a_disabled_user_at_the_door(db_conn, local_user):
    """Not only at `get_principal`: a switched-off user must not mint a session row at all."""
    store = AuthSessionStore(db_conn)
    asyncio.run(store.update_user_access(user_id_for(local_user), roles=[], disabled=True))
    backend = PasswordAuthenticationBackend(store, LoginThrottles())
    outcome = asyncio.run(backend.authenticate(local_user, PASSWORD, address="10.0.0.1"))
    assert outcome == LoginRefused("disabled")


def test_login_refuses_before_hashing_once_throttled(db_conn, local_user):
    """The rate limit also bounds the argon2 work an unauthenticated caller can demand."""
    throttles = LoginThrottles(by_username=LoginThrottle(limit=1, window_seconds=60))
    backend = PasswordAuthenticationBackend(AuthSessionStore(db_conn), throttles)
    assert asyncio.run(backend.authenticate(local_user, "wrong-password-here", address=None)).reason == "credentials"
    # Even the *correct* password is refused now — the window, not the secret, decides.
    assert asyncio.run(backend.authenticate(local_user, PASSWORD, address=None)) == LoginRefused("throttled")


def test_a_malformed_username_counts_against_the_address(db_conn):
    throttles = LoginThrottles(by_address=LoginThrottle(limit=2, window_seconds=60))
    backend = PasswordAuthenticationBackend(AuthSessionStore(db_conn), throttles)
    for _ in range(2):
        assert asyncio.run(backend.authenticate("!!", PASSWORD, address="10.0.0.9")).reason == "credentials"
    assert throttles.blocked(username="anything", address="10.0.0.9") is True


# --- the routes, end to end ---------------------------------------------------------------------


def test_password_only_server_signs_in_and_reaches_a_protected_route(password_client, local_user):
    """The whole point of the task, and the `SessionCookieProvider` regression in one test: no
    Google client is configured, yet a local login reaches `/api/auth/user`."""
    assert password_client.get("/api/auth/user").status_code == 401

    response = password_client.post("/api/auth/login", json={"username": local_user, "password": PASSWORD})
    assert response.status_code == 200, response.text
    assert response.json()["user_id"] == user_id_for(local_user)
    assert response.json()["must_change_password"] is False
    assert "session_id" in response.cookies

    me = password_client.get("/api/auth/user")
    assert me.status_code == 200, me.text
    assert me.json()["user_id"] == user_id_for(local_user)
    assert me.json()["must_change_password"] is False


def test_the_config_advertises_password_without_an_oauth2_provider(password_client):
    authentication = password_client.get("/api/config").json()["authentication"]
    assert authentication["enabled"] is True
    assert authentication["auth_types"] == ["password"]
    assert authentication["oauth2_providers"] == []


def test_a_wrong_password_and_an_unknown_user_are_indistinguishable(password_client, local_user):
    wrong = password_client.post("/api/auth/login", json={"username": local_user, "password": "nope-nope-nope"})
    unknown = password_client.post("/api/auth/login", json={"username": "nosuchuser", "password": "nope-nope-nope"})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json()["detail"] == unknown.json()["detail"]
    assert "session_id" not in wrong.cookies


def test_login_is_unavailable_when_the_provider_was_not_asked_for(no_password_client, local_user):
    """A local provider needs no configuration to work, so "off" has to be an explicit answer —
    otherwise every deployment silently grows a second way in."""
    response = no_password_client.post("/api/auth/login", json={"username": local_user, "password": PASSWORD})
    assert response.status_code == 503


def test_a_disabled_user_is_refused_with_403_not_401(password_client, db_conn, local_user):
    asyncio.run(AuthSessionStore(db_conn).update_user_access(user_id_for(local_user), roles=[], disabled=True))
    response = password_client.post("/api/auth/login", json={"username": local_user, "password": PASSWORD})
    assert response.status_code == 403


# --- which provider a login names (ADR 0053) ------------------------------------------------------


class _StubCredentialsProvider:
    """A second credentials provider, so "which one does /login ask?" stops being hypothetical.

    Refuses everything and counts its calls: what these tests assert is *reach* — which provider the
    route resolved to — not what that provider then answered.
    """

    name = "stub"
    display_name = "Stub credentials"
    kind = "credentials"

    def __init__(self) -> None:
        self.calls = 0

    async def authenticate(self, db, *, username: str, password: str, address: str | None) -> LoginRefused:  # noqa: ARG002
        self.calls += 1
        return LoginRefused("credentials")


@pytest.fixture
def stub_provider() -> _StubCredentialsProvider:
    return _StubCredentialsProvider()


@pytest.fixture
def two_credentials_client(monkeypatch, tenant, db_conn, stub_provider):
    """A project serving two credentials providers, with the **stub first**.

    The order matters to every test below: resolving to `providers[0]` — what the route used to do —
    would reach the stub, so a password login that still works is the assertion that the route
    resolves by name rather than by position.
    """
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    monkeypatch.delenv("LOCAL_PASSWORD_AUTH", raising=False)
    for var in SIGN_IN_ENV:
        monkeypatch.delenv(var, raising=False)
    google = OAuth2SignInProvider(
        AuthConfig(
            provider=GoogleOAuth2Provider,
            client_id="test-client-id",
            client_secret="test-secret",
            redirect_uri="http://localhost:8100/api/auth/callback/google",
        )
    )
    extension = auth([stub_provider, PasswordSignInProvider(), google])
    app = build_fastapi_app(adapters={}, db=db_conn, extensions={"auth": extension})
    with TestClient(app) as client:
        yield client


def test_a_login_naming_its_provider_reaches_that_one_not_the_first(two_credentials_client, stub_provider, local_user):
    """The regression this exists for: with the stub declared first, a `provider="password"` login
    must still sign in. Resolving by position would hand the secret to the stub instead."""
    response = two_credentials_client.post(
        "/api/auth/login", json={"username": local_user, "password": PASSWORD, "provider": "password"}
    )
    assert response.status_code == 200, response.text
    assert response.json()["user_id"] == user_id_for(local_user)
    assert stub_provider.calls == 0


def test_naming_the_other_provider_reaches_it(two_credentials_client, stub_provider, local_user):
    """The same account's real password, offered to the provider that does not hold it: refused,
    and the stub is what refused it."""
    response = two_credentials_client.post(
        "/api/auth/login", json={"username": local_user, "password": PASSWORD, "provider": "stub"}
    )
    assert response.status_code == 401
    assert stub_provider.calls == 1


def test_omitting_the_provider_with_two_installed_is_refused_rather_than_picked(
    two_credentials_client, stub_provider, local_user
):
    """A 400 naming both, not a silent pick — and refused before any provider is asked, so an
    unresolvable request costs no hashing and touches nobody's throttle."""
    response = two_credentials_client.post("/api/auth/login", json={"username": local_user, "password": PASSWORD})
    assert response.status_code == 400
    assert "stub" in response.json()["detail"] and "password" in response.json()["detail"]
    assert stub_provider.calls == 0
    assert "session_id" not in response.cookies


def test_naming_a_redirect_provider_is_a_400_not_a_404(two_credentials_client, local_user):
    """`google` is served here — it just cannot take a password. Answering 404 would deny the
    existence of a provider `/api/config` advertises, which is the more confusing lie."""
    response = two_credentials_client.post(
        "/api/auth/login", json={"username": local_user, "password": PASSWORD, "provider": "google"}
    )
    assert response.status_code == 400
    assert "google" in response.json()["detail"]


def test_naming_an_unknown_provider_is_a_404(two_credentials_client, local_user):
    response = two_credentials_client.post(
        "/api/auth/login", json={"username": local_user, "password": PASSWORD, "provider": "nope"}
    )
    assert response.status_code == 404


def test_omitting_the_provider_still_signs_in_when_there_is_only_one(password_client, local_user):
    """The back-compatibility guard: every deployment that exists today serves one credentials
    provider and sends no name, and this is the shape that must not break."""
    response = password_client.post("/api/auth/login", json={"username": local_user, "password": PASSWORD})
    assert response.status_code == 200, response.text
    assert "session_id" in response.cookies


def test_naming_the_only_provider_signs_in_too(password_client, local_user):
    response = password_client.post(
        "/api/auth/login", json={"username": local_user, "password": PASSWORD, "provider": "password"}
    )
    assert response.status_code == 200, response.text


def test_set_password_is_launcher_only_and_creates_the_account(password_client, db_conn, launcher: Launcher):
    """A password user has never signed in, so this route is the only thing that can bring the
    `auth/users` row into existence — without that the provider has no first login."""
    username = "n" + uuid.uuid4().hex[:10]
    user_id = user_id_for(username)
    body = {"password": "provisioned-by-an-admin"}
    try:
        assert password_client.put(f"/api/auth/admin/users/{user_id}/password", json=body).status_code == 401

        created = password_client.put(
            f"/api/auth/admin/users/{user_id}/password",
            headers=launcher.headers(SCOPE_ADMIN),
            json=body,
        )
        assert created.status_code == 204, created.text
        assert created.content == b""  # nothing password-shaped is ever echoed back

        signed_in = password_client.post("/api/auth/login", json={"username": username, "password": body["password"]})
        assert signed_in.status_code == 200, signed_in.text
        # An administrator-chosen password is one an administrator knows, so it is not the
        # holder's account until they replace it.
        assert signed_in.json()["must_change_password"] is True
        assert password_client.get("/api/auth/user").json()["must_change_password"] is True
    finally:
        with db_conn.write_sync("auth") as txn:
            txn.delete(CREDENTIALS, (user_id,))
            txn.delete(USERS, (user_id,))


def test_set_password_refuses_to_target_an_oauth2_identity(password_client, launcher: Launcher):
    """Otherwise this route staples a local password onto a Google user's directory row."""
    response = password_client.put(
        "/api/auth/admin/users/google_1234567890/password",
        headers=launcher.headers(SCOPE_ADMIN),
        json={"password": "long-enough-password"},
    )
    assert response.status_code == 422


def test_set_password_enforces_the_length_floor(password_client, launcher: Launcher):
    response = password_client.put(
        "/api/auth/admin/users/someuser/password",
        headers=launcher.headers(SCOPE_ADMIN),
        json={"password": "x" * (MIN_PASSWORD_LENGTH - 1)},
    )
    assert response.status_code == 422


def test_changing_a_password_needs_the_current_one_and_clears_the_forced_change(password_client, db_conn, local_user):
    store = AuthSessionStore(db_conn)
    user_id = user_id_for(local_user)
    asyncio.run(
        store.set_password(
            user_id,
            username=local_user,
            password_hash=asyncio.run(hash_password(PASSWORD)),
            must_change_password=True,
        )
    )
    assert (
        password_client.post("/api/auth/login", json={"username": local_user, "password": PASSWORD}).status_code == 200
    )
    assert password_client.get("/api/auth/user").json()["must_change_password"] is True

    # A valid session is not enough: whoever is at the keyboard must know the current secret.
    refused = password_client.post(
        "/api/auth/password", json={"current_password": "not-the-password", "new_password": "a-brand-new-password"}
    )
    assert refused.status_code == 401

    changed = password_client.post(
        "/api/auth/password", json={"current_password": PASSWORD, "new_password": "a-brand-new-password"}
    )
    assert changed.status_code == 204, changed.text
    assert password_client.get("/api/auth/user").json()["must_change_password"] is False

    # The caller stays signed in where they are, and the new secret is what works now.
    password_client.post("/api/auth/logout")
    assert (
        password_client.post("/api/auth/login", json={"username": local_user, "password": PASSWORD}).status_code == 401
    )
    assert (
        password_client.post(
            "/api/auth/login", json={"username": local_user, "password": "a-brand-new-password"}
        ).status_code
        == 200
    )


def test_changing_a_password_without_a_session_is_401(password_client):
    response = password_client.post(
        "/api/auth/password", json={"current_password": PASSWORD, "new_password": "a-brand-new-password"}
    )
    assert response.status_code == 401


# --- adding a local account from the operator console ---------------------------------------------


def _create(client, launcher, **body):
    payload = {"provider": "password", "roles": [], "must_change_password": True}
    payload.update(body)
    return client.post("/api/auth/admin/users", headers=launcher.headers(SCOPE_ADMIN), json=payload)


def _cleanup_local(db_conn, username: str) -> None:
    with db_conn.write_sync("auth") as txn:
        txn.delete(CREDENTIALS, (username,))
        txn.delete(USERS, (username,))


def test_the_console_creates_a_local_account_with_roles_in_one_call(password_client, launcher, db_conn):
    """The operator's whole intent in one request: an account that can sign in, already carrying the
    access they meant to grant. Two calls would leave a window where it has neither."""
    try:
        created = _create(
            password_client, launcher, username="ada.lovelace", password="a-long-enough-secret", roles=["admin"]
        )
        assert created.status_code == 201
        row = created.json()
        assert row["user_id"] == "ada.lovelace"
        assert row["provider"] == "password"
        assert row["roles"] == ["admin"]
        assert row["disabled"] is False
        # Not a pending grant: there is nothing to adopt, the account is real now.
        assert row["pending"] is False

        # And it signs in immediately, with the roles the console set.
        signed_in = password_client.post(
            "/api/auth/login", json={"username": "ada.lovelace", "password": "a-long-enough-secret"}
        )
        assert signed_in.status_code == 200
        assert signed_in.json()["must_change_password"] is True
        assert password_client.get("/api/auth/user").json()["groups"] == ["admin"]
    finally:
        _cleanup_local(db_conn, "ada.lovelace")


def test_a_created_account_never_leaks_its_secret(password_client, launcher, db_conn):
    try:
        row = _create(password_client, launcher, username="grace.hopper", password="another-long-secret").json()
        # The one response in this package that could plausibly be shaped like a credential record.
        # `provider: "password"` is the account's kind and is fine; a secret or a digest is not.
        assert "another-long-secret" not in json.dumps(row)
        assert not any("hash" in key or key == "password" for key in row)
        assert set(row) <= set(AdminUserResponse.model_fields)
    finally:
        _cleanup_local(db_conn, "grace.hopper")


def test_adding_an_existing_username_is_refused_rather_than_a_silent_reset(password_client, launcher, db_conn):
    """`PUT .../password` is the route that overwrites a secret, and it says so. "Add a user"
    resetting somebody's password by accident is the surprise this exists to prevent."""
    try:
        first = _create(password_client, launcher, username="ada.lovelace", password="the-first-secret")
        assert first.status_code == 201
        clash = _create(password_client, launcher, username="ADA.Lovelace", password="a-different-secret")
        assert clash.status_code == 409

        # The original secret still works — nothing was overwritten.
        assert (
            password_client.post(
                "/api/auth/login", json={"username": "ada.lovelace", "password": "the-first-secret"}
            ).status_code
            == 200
        )
    finally:
        _cleanup_local(db_conn, "ada.lovelace")


@pytest.mark.parametrize("password", ["", "short", "x" * 11])
def test_a_password_below_the_floor_is_refused(password_client, launcher, password):
    assert _create(password_client, launcher, username="ada.lovelace", password=password).status_code == 422


@pytest.mark.parametrize("username", ["", "ab", "1alice", "has_underscore", "UPPER!"])
def test_a_malformed_username_is_refused(password_client, launcher, username):
    assert _create(password_client, launcher, username=username, password="a-long-enough-secret").status_code == 422


def test_a_local_account_cannot_be_created_onto_an_oauth2_id(password_client, launcher):
    """The id spaces cannot overlap — `_` is not a legal local username, so `google_<sub>` is
    unreachable from this route however an administrator spells it."""
    refused = _create(password_client, launcher, username="google_1234", password="a-long-enough-secret")
    assert refused.status_code == 422


def test_creating_a_password_user_is_refused_when_the_provider_is_off(no_password_client, launcher):
    refused = _create(no_password_client, launcher, username="ada.lovelace", password="a-long-enough-secret")
    assert refused.status_code == 422
    assert "password" in refused.json()["detail"]


def test_the_console_is_told_the_password_provider_is_available(password_client, launcher):
    listing = password_client.get("/api/auth/admin/users", headers=launcher.headers(SCOPE_ADMIN))
    assert listing.headers["x-ragbits-directory-providers"] == "password"
    # With no Google client configured, `password` is the only thing that could sign anyone in.
    assert listing.headers["x-ragbits-directory-roles"] == "admin"


def test_a_local_account_can_be_banned_and_its_roles_changed(password_client, launcher, db_conn):
    """The two things the console's row controls do, against a local account: they go through the
    same PATCH every other row uses, because the local id is path-safe by construction."""
    try:
        created = _create(
            password_client, launcher, username="ada.lovelace", password="a-long-enough-secret", roles=["admin"]
        ).json()

        patched = password_client.patch(
            f"/api/auth/admin/users/{created['user_id']}",
            headers=launcher.headers(SCOPE_ADMIN),
            json={"roles": [], "disabled": True},
        )
        assert patched.status_code == 200
        assert patched.json() == {**patched.json(), "roles": [], "disabled": True}

        # Banned means it cannot sign in — refused at the door, distinguishably from a bad password.
        refused = password_client.post(
            "/api/auth/login", json={"username": "ada.lovelace", "password": "a-long-enough-secret"}
        )
        assert refused.status_code == 403
    finally:
        _cleanup_local(db_conn, "ada.lovelace")
