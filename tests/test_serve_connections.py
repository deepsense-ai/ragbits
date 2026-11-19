"""Connections: the grant store, the ``/api/connections`` routes (dispatched through the
``CredentialResolver``/``Connectable`` protocols), and per-turn toolset assembly.

Runs against the shared embedded ``db_conn`` database. Connection tables (``connections/grants``/
``connections/oauth_states``) are not tenant-scoped, so each test uses a unique ``scope_key`` —
isolation by key uniqueness, no cleanup needed (the db file dies with the session).
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import types
import uuid
from datetime import datetime, timedelta, timezone
from typing import Literal, get_type_hints
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from launcher_credential import signed_user_headers
from rb2.auth import extension as auth_extension
from rb2.connections import (
    GOOGLE,
    ConnectionGrantStore,
    ConnectionSpec,
    NormalizedToken,
    OAuth2ProviderConfig,
    OAuth2Resolver,
    StaticApiKeyResolver,
    connection_credential,
)
from rb2.connections import connections as connections_catalog
from rb2.connections.router import _popup_result_response
from rb2.connections.store import GRANTS, OAUTH_STATES, GrantRevoked, PendingAuthorization
from rb2.connections.tools import _credential_for, describe_tools, resolve_connected_tools
from rb2.core.capability import Capability, reset_turn_capabilities, set_turn_capabilities
from rb2.core.registration import UserContext
from rb2.serve.app import build_fastapi_app
from rb2.web import WebChannel


async def _under_capability(catalog, user_context, render):
    """The old ``(catalog, user_context)`` edge shape on top of ADR 0038: resolve the turn's
    connections, install them as the turn's capability set the way the runtime does, and render
    them with the adapter package's catalog-free ``build_tools()``."""
    resolved = await resolve_connected_tools(catalog, user_context)
    token = set_turn_capabilities(Capability(tools=[spec for connected in resolved for spec in connected.specs]))
    try:
        return render()
    finally:
        reset_turn_capabilities(token)


_EMBED_SECRET = "test-connections-secret"


def _catalog_extension(catalog):
    """The connections extension carrying an already-built spec dict — how a test app declares
    its connections since the extraction."""
    ext = connections_catalog()
    for spec in catalog.values():
        ext.add(spec.id, display_name=spec.display_name, resolver=spec.resolver, description=spec.description)
    return ext


def _future(**kw) -> datetime:
    return datetime.now(timezone.utc) + timedelta(**kw)


def _resolver(scopes: list[str] | None = None, *, scope_kind: Literal["user", "tenant"] = "user") -> OAuth2Resolver:
    return OAuth2Resolver(provider=GOOGLE, scopes=scopes or ["s"], scope_kind=scope_kind)


@pytest.fixture
def conn_user():
    """A unique connection scope_key — connection tables have no tenant_id to scope by, so
    isolation comes from the key alone (no cleanup: the session db file is throwaway)."""
    return f"google_conn_{uuid.uuid4().hex[:8]}"


def _backdate_oauth_state(db_conn, state: str) -> None:
    """Push a stored CSRF state past its TTL (was ``UPDATE ... SET expires_at = now() - 1h``)."""
    with db_conn.write_sync() as txn:
        row = txn.get(OAUTH_STATES, (state,))
        assert row is not None
        row["expires_at"] = datetime.now(timezone.utc) - timedelta(hours=1)
        txn.put(OAUTH_STATES, (state,), row)


def _grant_rows_for(db_conn, scope_key: str) -> list[dict]:
    with db_conn.read() as view:
        return [row for _key, row in view.prefix(GRANTS, scope_key)]


def _credential_data(
    *, access_token: str = "t", refresh_token: str | None = "r", scopes: list[str] | None = None
) -> dict:
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "Bearer",
        "scopes": scopes or ["s"],
    }


# --- ConnectionGrantStore ---------------------------------------------------------------------


async def test_grant_roundtrip_get_delete(db_conn, conn_user):
    store = ConnectionGrantStore(db_conn)
    await store.upsert_grant(
        scope_key=conn_user,
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="tok-1", refresh_token="refresh-1"),
        expires_at=_future(hours=1),
    )

    grant = await store.get_grant(conn_user, "google-calendar")
    assert grant is not None
    assert grant.credential_data["access_token"] == "tok-1"
    assert grant.credential_data["refresh_token"] == "refresh-1"
    assert grant.is_expired is False

    assert await store.delete_grant(conn_user, "google-calendar") is True
    assert await store.get_grant(conn_user, "google-calendar") is None
    assert await store.delete_grant(conn_user, "google-calendar") is False  # already gone


async def test_upsert_grant_overwrites_credential_data(db_conn, conn_user):
    store = ConnectionGrantStore(db_conn)
    await store.upsert_grant(
        scope_key=conn_user,
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="tok-1", refresh_token="refresh-original"),
        expires_at=_future(hours=1),
    )
    # A refresh: caller reads the old grant first (to preserve fields it isn't changing, e.g. an
    # unrotated refresh token), then upserts the merged blob — that merge is the resolver's job, not
    # the store's, so this just checks the store applies whatever blob it's given.
    await store.upsert_grant(
        scope_key=conn_user,
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="tok-2", refresh_token="refresh-original"),
        expires_at=_future(hours=2),
    )
    grant = await store.get_grant(conn_user, "google-calendar")
    assert grant is not None
    assert grant.credential_data["access_token"] == "tok-2"
    assert grant.credential_data["refresh_token"] == "refresh-original"


async def test_list_grants(db_conn, conn_user):
    store = ConnectionGrantStore(db_conn)
    for connection_id in ("google-calendar", "google-drive"):
        await store.upsert_grant(
            scope_key=conn_user,
            connection_id=connection_id,
            credential_data=_credential_data(),
            expires_at=_future(hours=1),
        )
    grants = await store.list_grants(conn_user)
    assert {g.connection_id for g in grants} == {"google-calendar", "google-drive"}

    # An empty scope is a PREFIX matching every grant in the table — every user's. Refused rather
    # than answered, so a caller that failed to identify anyone hears about its bug.
    with pytest.raises(ValueError, match="real scope_key"):
        await store.list_grants("")


async def test_oauth_state_consumed_exactly_once(db_conn, conn_user):
    store = ConnectionGrantStore(db_conn, tenant_id="acme")
    state = f"state-{uuid.uuid4().hex}"
    await store.save_oauth_state(
        state, scope_key=conn_user, connection_id="google-calendar", return_to="http://localhost:5173/"
    )
    # The state row carries the minting caller's tenant: the callback route has no principal, and
    # the grant it writes has to name its scope (#282).
    assert await store.consume_oauth_state(state) == PendingAuthorization(
        scope_key=conn_user,
        connection_id="google-calendar",
        tenant_id="acme",
        return_to="http://localhost:5173/",
        # The authorization generation it was minted at, which its callback is fenced on (ADR 0202).
        epochs={"google-calendar": 0},
    )
    assert await store.consume_oauth_state(state) is None  # already consumed
    assert await store.consume_oauth_state("never-existed") is None


async def test_expired_oauth_state_not_consumable(db_conn, conn_user):
    store = ConnectionGrantStore(db_conn)
    state = f"state-{uuid.uuid4().hex}"
    await store.save_oauth_state(state, scope_key=conn_user, connection_id="google-calendar", return_to=None)
    _backdate_oauth_state(db_conn, state)
    assert await store.consume_oauth_state(state) is None


# --- encryption at rest -------------------------------------------------------------------------


def _raw_credential_data(db_conn, scope_key: str, connection_id: str) -> str:
    with db_conn.read() as view:
        row = view.get(GRANTS, (scope_key, connection_id))
    assert row is not None
    return row["credential_data"]


async def test_grant_encrypted_when_key_configured(monkeypatch, db_conn, conn_user):
    from cryptography.fernet import Fernet

    monkeypatch.setenv("RAGBITS_CONNECTION_ENCRYPTION_KEY", Fernet.generate_key().decode())
    store = ConnectionGrantStore(db_conn)
    await store.upsert_grant(
        scope_key=conn_user,
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="super-secret-token"),
        expires_at=_future(hours=1),
    )

    raw = _raw_credential_data(db_conn, conn_user, "google-calendar")
    assert raw.startswith("enc:")
    assert "super-secret-token" not in raw  # proves it's actually encrypted, not just prefixed

    grant = await store.get_grant(conn_user, "google-calendar")
    assert grant is not None
    assert grant.credential_data["access_token"] == "super-secret-token"


async def test_grant_stored_plaintext_without_key(monkeypatch, db_conn, conn_user):
    monkeypatch.delenv("RAGBITS_CONNECTION_ENCRYPTION_KEY", raising=False)
    store = ConnectionGrantStore(db_conn)
    await store.upsert_grant(
        scope_key=conn_user,
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="visible-token"),
        expires_at=_future(hours=1),
    )
    raw = _raw_credential_data(db_conn, conn_user, "google-calendar")
    assert raw.startswith("plain:")
    assert "visible-token" in raw  # today's behavior, unchanged when no key is configured


async def test_plaintext_warning_fires_once_per_process(monkeypatch, db_conn, conn_user, caplog):
    import rb2.connections.store as store_module

    monkeypatch.delenv("RAGBITS_CONNECTION_ENCRYPTION_KEY", raising=False)
    monkeypatch.setattr(store_module, "_warned_plaintext", False)
    store = ConnectionGrantStore(db_conn)
    with caplog.at_level("WARNING", logger="rb2.connections.store"):
        for connection_id in ("google-calendar", "google-drive"):
            await store.upsert_grant(
                scope_key=conn_user,
                connection_id=connection_id,
                credential_data=_credential_data(),
                expires_at=_future(hours=1),
            )
    warnings = [r for r in caplog.records if "plaintext" in r.message]
    assert len(warnings) == 1  # fires once, not once per grant written


async def test_cleanup_loop_sweeps_immediately_not_an_hour_from_now(db_conn, conn_user):
    """The loop used to `sleep(3600)` *first*. A server that restarts more often than that — a deploy, a
    crash loop, every local dev run — would then never sweep at all, and the table this loop exists to
    bound would grow forever. Testing the sweep *function* alone (below) passed while that shipped.

    So: start the real loop, and assert the expired row is gone without advancing any clock.
    """
    from rb2.connections import connections as connections_ext

    store = ConnectionGrantStore(db_conn)
    await store.save_oauth_state("stale-on-boot-0123456789", scope_key=conn_user, connection_id="c", return_to=None)
    _backdate_oauth_state(db_conn, "stale-on-boot-0123456789")

    ext = connections_ext()
    state = types.SimpleNamespace(db=db_conn)
    fake_app = types.SimpleNamespace(state=state)
    lifespan = ext.lifespan(fake_app)
    await lifespan.__aenter__()
    try:
        swept = False
        for _ in range(50):  # the first sweep is immediate; give it a moment to land
            await asyncio.sleep(0.05)
            with db_conn.read() as view:
                swept = view.get(OAUTH_STATES, ("stale-on-boot-0123456789",)) is None
            if swept:
                break
        assert swept, "the cleanup loop did not sweep on startup — it is still sleeping first"
    finally:
        await lifespan.__aexit__(None, None, None)


@pytest.mark.parametrize("state", ["short", "a.jwt.with-dots-0123456789", "x" * 129])
async def test_a_state_the_callback_would_never_look_up_is_refused_when_saved(db_conn, conn_user, state):
    with pytest.raises(ValueError):
        await ConnectionGrantStore(db_conn).save_oauth_state(
            state, scope_key=conn_user, connection_id="c", return_to=None
        )


async def test_sweep_prunes_expired_oauth_states_but_never_grants(db_conn, conn_user):
    """Every abandoned authorize flow leaves a `connections/oauth_states` row behind, and the
    TTL only makes it unreadable — the periodic sweep is the only thing that deletes it, or the
    table grows without bound on a long-running server.

    Grants are the deliberate exception: there `expires_at` means "refresh before use", not "row is
    garbage", so an expired grant must survive the sweep (it still holds the refresh token).
    """
    from rb2.connections import sweep_expired_states

    store = ConnectionGrantStore(db_conn)
    await store.save_oauth_state("stale-state-0123456789", scope_key=conn_user, connection_id="c", return_to=None)
    await store.save_oauth_state("live-state-0123456789", scope_key=conn_user, connection_id="c", return_to=None)
    _backdate_oauth_state(db_conn, "stale-state-0123456789")
    await store.upsert_grant(
        scope_key=conn_user,
        connection_id="google-calendar",
        credential_data=_credential_data(refresh_token="still-usable"),
        expires_at=_future(hours=-1),  # expired access token — the grant is still the refresh token's home
    )

    await sweep_expired_states(db_conn)

    with db_conn.read() as view:
        remaining = {key[0] for key, row in view.prefix(OAUTH_STATES) if row["scope_key"] == conn_user}
    assert remaining == {"live-state-0123456789"}  # the expired one is gone, the live one untouched

    grant = await store.get_grant(conn_user, "google-calendar")
    assert grant is not None
    assert grant.credential_data["refresh_token"] == "still-usable"


async def test_an_unreadable_grant_can_still_be_reconnected(monkeypatch, db_conn, conn_user):
    """The encryption key was rotated (or the row is corrupt, or predates encryption): the stored grant
    can no longer be decoded, and `get_grant` *raises*.

    That must not become a dead end. It used to: the panel degraded to "Disconnected" (it catches the
    failure), the user clicked Connect — and both `begin_authorize` and `handle_callback` then blew up
    on the very row they were trying to replace, with no way back except deleting it by hand.

    A grant we cannot read is no grant: authorize forces a fresh consent, and the callback overwrites
    the unreadable row. The connection heals itself.
    """
    from cryptography.fernet import Fernet

    # The reconnect path calls begin_authorize -> _credentials(); give the Google resolver explicit
    # creds so the test doesn't depend on real GOOGLE_CLIENT_ID/SECRET from .env (CI has none).
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setenv("RAGBITS_CONNECTION_ENCRYPTION_KEY", Fernet.generate_key().decode())
    store = ConnectionGrantStore(db_conn)
    await store.upsert_grant(
        scope_key=conn_user,
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="old", refresh_token="old-refresh"),
        expires_at=_future(hours=1),
    )
    monkeypatch.setenv("RAGBITS_CONNECTION_ENCRYPTION_KEY", Fernet.generate_key().decode())  # rotated
    with pytest.raises(RuntimeError):  # the row really is unreadable now
        await store.get_grant(conn_user, "google-calendar")

    resolver = _resolver()

    # 1. the user clicks Connect: it must work, and must force consent (that is what returns a refresh
    #    token — without it the replacement grant would be born unusable).
    authorize_url, state = await resolver.begin_authorize(
        scope_key=conn_user, connection_id="google-calendar", store=store
    )
    assert "prompt=consent" in authorize_url
    assert state

    # 2. the callback overwrites the unreadable row with a usable grant
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.post("https://oauth2.googleapis.com/token").mock(
            return_value=httpx.Response(
                200, json={"access_token": "fresh", "refresh_token": "fresh-refresh", "expires_in": 3600}
            )
        )
        ok = await resolver.handle_callback(
            code="abc", error=None, scope_key=conn_user, connection_id="google-calendar", store=store
        )
    assert ok is True
    healed = await store.get_grant(conn_user, "google-calendar")
    assert healed is not None
    assert healed.credential_data["access_token"] == "fresh"
    assert healed.credential_data["refresh_token"] == "fresh-refresh"


# --- StaticApiKeyResolver: the non-OAuth, non-interactive path ---------------------------------


async def test_static_api_key_resolver_reads_env(monkeypatch, db_conn, conn_user):
    resolver = StaticApiKeyResolver(env_var="TEST_STATIC_TOOL_KEY")
    store = ConnectionGrantStore(db_conn)

    monkeypatch.delenv("TEST_STATIC_TOOL_KEY", raising=False)
    assert await resolver.resolve(None, store=store, scope_key=conn_user, connection_id="static-tool") is None

    monkeypatch.setenv("TEST_STATIC_TOOL_KEY", "sk-configured")
    assert (
        await resolver.resolve(None, store=store, scope_key=conn_user, connection_id="static-tool") == "sk-configured"
    )


@pytest.mark.parametrize("workspace_entry", [True, False])
def test_the_workspace_entry_is_published_as_the_application_set_it(workspace_entry):
    assert connections_catalog(workspace_entry=workspace_entry).config() == {
        "available": [],
        "workspace_entry": workspace_entry,
    }


def test_static_api_key_resolver_is_not_connectable():
    from rb2.connections import Connectable

    assert not isinstance(StaticApiKeyResolver(env_var="X"), Connectable)


# --- OAuth2Resolver: the provider's parser owns the token-response shape -----------------------
#
# Token responses are not all flat: `OAuth2ProviderConfig.parse_token_response` exists precisely so
# a provider can nest its token (Slack) where Google puts it at the top level. `_NESTED` below is
# that second shape — the resolver must never test the raw payload for a top-level `access_token`,
# or the extension point is dead on arrival.


def _parse_nested_token(payload: dict) -> NormalizedToken:
    inner = payload["authed_user"]
    return NormalizedToken(
        access_token=inner["access_token"],
        refresh_token=inner.get("refresh_token"),
        token_type=inner.get("token_type", "Bearer"),
        expires_in=int(inner.get("expires_in", 3600)),
        scopes=str(inner.get("scope", "")).split(),
    )


_NESTED = OAuth2ProviderConfig(
    name="nested",
    authorize_url="https://nested.example/authorize",
    token_url="https://nested.example/token",
    parse_token_response=_parse_nested_token,
)


def _nested_resolver() -> OAuth2Resolver:
    # Only the built-in GOOGLE provider falls back to GOOGLE_CLIENT_ID/SECRET.
    return OAuth2Resolver(provider=_NESTED, scopes=["s"], client_id="cid", client_secret="secret")


def _nested_payload(access_token: str, refresh_token: str | None = None) -> dict:
    inner = {"access_token": access_token, "expires_in": 3600}
    if refresh_token:
        inner["refresh_token"] = refresh_token
    return {"ok": True, "authed_user": inner}


async def test_callback_accepts_a_provider_whose_token_is_not_top_level(db_conn, conn_user):
    resolver, store = _nested_resolver(), ConnectionGrantStore(db_conn)
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.post(_NESTED.token_url).mock(
            return_value=httpx.Response(200, json=_nested_payload("nested-access", "nested-refresh"))
        )
        ok = await resolver.handle_callback(
            code="abc", error=None, scope_key=conn_user, connection_id="nested", store=store
        )
    assert ok is True
    grant = await store.get_grant(conn_user, "nested")
    assert grant is not None
    assert grant.credential_data["access_token"] == "nested-access"


async def test_refresh_accepts_a_provider_whose_token_is_not_top_level(db_conn, conn_user):
    resolver, store = _nested_resolver(), ConnectionGrantStore(db_conn)
    await store.upsert_grant(
        scope_key=conn_user,
        connection_id="nested",
        credential_data=_credential_data(access_token="stale", refresh_token="nested-refresh"),
        expires_at=_future(hours=-1),  # expired -> must refresh
    )
    grant = await store.get_grant(conn_user, "nested")
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.post(_NESTED.token_url).mock(return_value=httpx.Response(200, json=_nested_payload("fresh-nested")))
        credential = await resolver.resolve(grant, store=store, scope_key=conn_user, connection_id="nested")
    assert credential == "fresh-nested"


async def test_token_response_the_parser_rejects_is_not_a_grant(db_conn, conn_user):
    """A 200 whose body the provider's parser can't read (here: the nested key is missing) must be
    rejected, quietly — a resolver that raises would take the whole request/agent turn down with it."""
    resolver, store = _nested_resolver(), ConnectionGrantStore(db_conn)
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.post(_NESTED.token_url).mock(return_value=httpx.Response(200, json={"ok": False}))
        ok = await resolver.handle_callback(
            code="abc", error=None, scope_key=conn_user, connection_id="nested", store=store
        )
    assert ok is False
    assert await store.get_grant(conn_user, "nested") is None


async def test_callback_preserves_an_existing_refresh_token_when_the_response_omits_one(db_conn, conn_user):
    """The Google reconnect path. `begin_authorize` skips `prompt=consent` once a refresh token is
    stored, so the provider returns none on the re-grant — overwriting the stored one with None
    would leave a connection that dies the moment this access token expires."""
    resolver, store = _nested_resolver(), ConnectionGrantStore(db_conn)
    await store.upsert_grant(
        scope_key=conn_user,
        connection_id="nested",
        credential_data=_credential_data(access_token="old-access", refresh_token="original-refresh"),
        expires_at=_future(hours=1),
    )
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.post(_NESTED.token_url).mock(
            return_value=httpx.Response(200, json=_nested_payload("new-access"))  # no refresh_token
        )
        ok = await resolver.handle_callback(
            code="abc", error=None, scope_key=conn_user, connection_id="nested", store=store
        )
    assert ok is True
    grant = await store.get_grant(conn_user, "nested")
    assert grant is not None
    assert grant.credential_data["access_token"] == "new-access"
    assert grant.credential_data["refresh_token"] == "original-refresh"  # preserved, not nulled


async def test_callback_stores_a_rotated_refresh_token_over_the_existing_one(db_conn, conn_user):
    """The other half: a provider that *does* rotate refresh tokens must not have the stale one kept."""
    resolver, store = _nested_resolver(), ConnectionGrantStore(db_conn)
    await store.upsert_grant(
        scope_key=conn_user,
        connection_id="nested",
        credential_data=_credential_data(access_token="old-access", refresh_token="original-refresh"),
        expires_at=_future(hours=1),
    )
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.post(_NESTED.token_url).mock(
            return_value=httpx.Response(200, json=_nested_payload("new-access", "rotated-refresh"))
        )
        await resolver.handle_callback(code="abc", error=None, scope_key=conn_user, connection_id="nested", store=store)
    grant = await store.get_grant(conn_user, "nested")
    assert grant is not None
    assert grant.credential_data["refresh_token"] == "rotated-refresh"


# --- a fake, non-Google resolver — proves the router/toolset builder are provider-agnostic -----


class _FakeInteractiveResolver:
    """Minimal ``CredentialResolver`` + ``Connectable`` that talks to no real provider at all —
    exercising this through the real router/toolset-builder code paths is the clearest possible
    demonstration that neither imports or branches on anything Google-specific."""

    def __init__(self) -> None:
        self.authorize_calls = 0

    def scope_key_for(self, *, user_id: str, tenant_id: str) -> str:
        return user_id

    async def begin_authorize(self, *, scope_key, connection_id, store) -> tuple[str, str]:
        self.authorize_calls += 1
        return f"https://fake.example/authorize?scope_key={scope_key}", f"fake-state-{scope_key}"

    async def handle_callback(self, *, code, error, scope_key, connection_id, store) -> bool:
        if error or not code:
            return False
        await store.upsert_grant(
            scope_key=scope_key,
            connection_id=connection_id,
            credential_data={"token": f"fake-token-for-{code}"},
            expires_at=None,
        )
        return True

    async def resolve(self, grant, *, store, scope_key, connection_id) -> str | None:
        return None if grant is None else grant.credential_data.get("token")


async def test_fake_resolver_full_roundtrip_through_store(db_conn, conn_user):
    """No FastAPI involved — just proves the protocol methods compose correctly end to end."""
    resolver = _FakeInteractiveResolver()
    store = ConnectionGrantStore(db_conn)

    authorize_url, state = await resolver.begin_authorize(scope_key=conn_user, connection_id="fake", store=store)
    assert conn_user in authorize_url
    assert resolver.authorize_calls == 1

    ok = await resolver.handle_callback(code="abc", error=None, scope_key=conn_user, connection_id="fake", store=store)
    assert ok is True

    grant = await store.get_grant(conn_user, "fake")
    assert grant is not None
    credential = await resolver.resolve(grant, store=store, scope_key=conn_user, connection_id="fake")
    assert credential == "fake-token-for-abc"


# --- /api/connections routes, end to end ------------------------------------------------------


def _with_identity(extensions: dict) -> dict:
    """Add the auth extension to a pinned extension set.

    Identity is contributed by an extension now (ADR 0039), so an app built with an explicit
    ``extensions=`` set — as these tests do, to pin one connection catalog — has no way to
    recognize a caller unless one is installed. Without it every route below would 401 on the
    embed bearer token the fixture mints, which is correct behaviour and not what is under test.
    """
    return {"auth": auth_extension(), **extensions}


#: The scope the `conn_client` app's connection declares. Named so the fixture's resolver and the
#: grants seeded against it cannot drift apart — `resolve` compares the two.
_CONN_CLIENT_SCOPE = "https://www.googleapis.com/auth/calendar.events"


@pytest.fixture
def conn_client(monkeypatch, tenant, db_conn):
    """App + client with one declared connection, Google creds, and embed-token auth enabled."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("EMBED_SIGNING_SECRET", _EMBED_SECRET)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setenv("BASE_URL", "http://localhost:8100")
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", "http://localhost:5173")
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    catalog = {
        "google-calendar": ConnectionSpec(
            id="google-calendar",
            display_name="Google Calendar",
            description="calendar events",
            resolver=_resolver([_CONN_CLIENT_SCOPE]),
        )
    }
    app = build_fastapi_app(
        adapters={},
        db=db_conn,
        extensions=_with_identity({"web": WebChannel().extension(), "connections": _catalog_extension(catalog)}),
    )
    with TestClient(app) as client:
        yield client


def _bearer(user_id: str) -> dict[str, str]:
    return signed_user_headers(user_id, user_id)


def test_list_connections_requires_auth(conn_client):
    assert conn_client.get("/api/connections").status_code == 401


def _seed_grant(
    db_conn,
    user_id: str,
    connection_id: str = "google-calendar",
    *,
    refresh_token: str = "r",
    expires_in_hours: int = 1,
    scopes: list[str] | None = None,
) -> None:
    """A stored grant for the `conn_client` app's one connection.

    Seeded with that connection's declared scopes by default, because `resolve` refuses a grant that
    no longer covers them — a fixture writing some other scope reads as "the app widened its scopes
    since this was granted", and every test through this helper would get Disconnected.
    """

    async def _run():
        await ConnectionGrantStore(db_conn).upsert_grant(
            scope_key=_scope_of(user_id, user_id),
            connection_id=connection_id,
            credential_data=_credential_data(
                access_token="t", refresh_token=refresh_token, scopes=scopes or [_CONN_CLIENT_SCOPE]
            ),
            expires_at=_future(hours=expires_in_hours),
        )

    asyncio.run(_run())


def test_list_connections_reports_status(conn_client, db_conn, conn_user):
    resp = conn_client.get("/api/connections", headers=_bearer(conn_user))
    assert resp.status_code == 200
    body = resp.json()["connections"]
    assert body == [
        {
            "id": "google-calendar",
            "display_name": "Google Calendar",
            "description": "calendar events",
            "connected": False,
            "connectable": True,  # an OAuth2 connection has a consent flow, so the widget may offer Connect
            "authorized": True,  # this one declares no `required_role`, so nobody needs one (ADR 0074)
        }
    ]

    _seed_grant(db_conn, conn_user)
    connected = conn_client.get("/api/connections", headers=_bearer(conn_user)).json()["connections"]
    assert connected[0]["connected"] is True


class _Rendezvous:
    """Releases only once ``n`` callers have arrived — so "these ran concurrently" is testable
    without a sleep race. The ``Event`` is built on first arrival, inside the app's own loop."""

    def __init__(self, n: int) -> None:
        self.n = n
        self.arrived = 0
        self.event: asyncio.Event | None = None

    async def arrive(self) -> None:
        if self.event is None:
            self.event = asyncio.Event()
        self.arrived += 1
        if self.arrived >= self.n:
            self.event.set()
        await asyncio.wait_for(self.event.wait(), timeout=2)


class _RendezvousResolver:
    """Answers "connected" only if a sibling connection is being probed at the same moment."""

    def __init__(self, rendezvous: _Rendezvous) -> None:
        self._rendezvous = rendezvous

    def scope_key_for(self, *, user_id: str, tenant_id: str) -> str:
        return user_id

    async def resolve(self, grant, *, store, scope_key, connection_id) -> str | None:
        await self._rendezvous.arrive()
        return "token"


def test_list_connections_probes_its_connections_concurrently(monkeypatch, tenant, db_conn, conn_user):
    """An app declaring one connection per capability (four Google ones is the shape that prompted
    this) paid four provider round trips end-to-end on every panel load where the tokens had
    expired — and the panel polls. The probes are independent reads of independent grants.

    Both resolvers block until the other arrives, so a sequential loop cannot get past the first:
    it times out, degrades that connection to Disconnected, and the assertion below fails.
    """
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("EMBED_SIGNING_SECRET", _EMBED_SECRET)
    monkeypatch.setenv("BASE_URL", "http://localhost:8100")
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    rendezvous = _Rendezvous(2)
    catalog = {
        f"c{i}": ConnectionSpec(
            id=f"c{i}", display_name=f"C{i}", description=None, resolver=_RendezvousResolver(rendezvous)
        )
        for i in (1, 2)
    }
    app = build_fastapi_app(
        adapters={},
        db=db_conn,
        extensions=_with_identity({"web": WebChannel().extension(), "connections": _catalog_extension(catalog)}),
    )

    with TestClient(app) as client:
        body = client.get("/api/connections", headers=_bearer(conn_user)).json()["connections"]

    assert [c["connected"] for c in body] == [True, True]
    # Order still follows the declared catalog — `gather` preserves it, and the widget renders in it.
    assert [c["id"] for c in body] == ["c1", "c2"]


def test_list_connections_reports_a_revoked_grant_as_disconnected(conn_client, db_conn, conn_user):
    """The grant row outlives the user revoking access at the provider — so "a row exists" is not the
    same question as "the connection works". If the refresh fails, the panel must say Disconnected;
    reporting Connected would show a green light while the agent silently loses the tools every turn
    (`resolve_connected_tools` skips exactly what `resolve` returns None for)."""
    _seed_grant(db_conn, conn_user, refresh_token="revoked-refresh", expires_in_hours=-1)
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.post("https://oauth2.googleapis.com/token").mock(
            return_value=httpx.Response(400, json={"error": "invalid_grant"})
        )
        resp = conn_client.get("/api/connections", headers=_bearer(conn_user))
    assert resp.status_code == 200
    assert resp.json()["connections"][0]["connected"] is False


def test_list_connections_makes_no_network_call_for_a_live_grant(conn_client, db_conn, conn_user):
    """Asking the resolver rather than just the row costs nothing while the token is still valid — it
    is a dict read, no token round trip. Guards against the panel turning into N provider calls."""
    _seed_grant(db_conn, conn_user)
    with respx.mock(assert_all_called=False) as respx_mock:  # the point is that it is *not* called
        token_endpoint = respx_mock.post("https://oauth2.googleapis.com/token")
        connected = conn_client.get("/api/connections", headers=_bearer(conn_user)).json()["connections"]
    assert connected[0]["connected"] is True
    assert not token_endpoint.called


def test_list_connections_degrades_undecryptable_grant_instead_of_500(conn_client, db_conn, conn_user):
    """A grant that can no longer be decoded (e.g. RAGBITS_CONNECTION_ENCRYPTION_KEY was rotated or
    removed after it was written) must report that one connection as disconnected, never crash the
    whole /api/connections list for every other connection too."""
    _seed_grant(db_conn, conn_user)
    with db_conn.write_sync() as txn:
        row = txn.get(GRANTS, (_scope_of(conn_user, conn_user), "google-calendar"))
        assert row is not None
        row["credential_data"] = "enc:not-a-valid-fernet-token"
        txn.put(GRANTS, (_scope_of(conn_user, conn_user), "google-calendar"), row)
    resp = conn_client.get("/api/connections", headers=_bearer(conn_user))
    assert resp.status_code == 200
    assert resp.json()["connections"][0]["connected"] is False


def test_authorize_forces_consent_only_without_refresh_token(conn_client, db_conn, conn_user):
    first = conn_client.get("/api/connections/google-calendar/authorize", headers=_bearer(conn_user))
    assert first.status_code == 200
    url = first.json()["authorize_url"]
    assert "access_type=offline" in url
    # Never incremental: Google would fold every scope this client was ever granted — by the other
    # connections, or by another app on the same client — into a Calendar consent screen.
    assert "include_granted_scopes" not in url
    assert "prompt=consent" in url  # no prior grant
    assert "calendar.events" in url

    _seed_grant(db_conn, conn_user, refresh_token="have-refresh")
    second = conn_client.get("/api/connections/google-calendar/authorize", headers=_bearer(conn_user))
    assert "prompt=consent" not in second.json()["authorize_url"]  # refresh token already stored


def test_authorize_unknown_connection_404(conn_client, conn_user):
    resp = conn_client.get("/api/connections/nope/authorize", headers=_bearer(conn_user))
    assert resp.status_code == 404


def test_authorize_non_connectable_connection_404(monkeypatch, tenant, db_conn, conn_user):
    """A StaticApiKeyResolver-backed connection has no interactive flow — /authorize 404s."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("EMBED_SIGNING_SECRET", _EMBED_SECRET)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    catalog = {
        "static-tool": ConnectionSpec(
            id="static-tool", display_name="Static Tool", resolver=StaticApiKeyResolver(env_var="TEST_STATIC_TOOL_KEY")
        )
    }
    app = build_fastapi_app(
        adapters={},
        db=db_conn,
        extensions=_with_identity({"web": WebChannel().extension(), "connections": _catalog_extension(catalog)}),
    )
    with TestClient(app) as client:
        resp = client.get("/api/connections/static-tool/authorize", headers=_bearer(conn_user))
    assert resp.status_code == 404


def test_authorize_callback_grants_and_lists_connected(conn_client, db_conn, conn_user):
    with respx.mock(assert_all_called=False) as respx_mock:
        respx_mock.post("https://oauth2.googleapis.com/token").mock(
            return_value=httpx.Response(
                200,
                json={
                    "access_token": "granted-access-token",
                    "refresh_token": "granted-refresh-token",
                    "expires_in": 3600,
                    "scope": "https://www.googleapis.com/auth/calendar.events",
                    "token_type": "Bearer",
                },
            )
        )
        authorize = conn_client.get(
            "/api/connections/google-calendar/authorize",
            params={"return_to": "http://localhost:5173/"},
            headers=_bearer(conn_user),
        )
        state = authorize.json()["state"]

        callback = conn_client.get(f"/api/connections/callback?code=fake-code&state={state}")
        assert callback.status_code == 200
        assert "window.close()" in callback.text
        assert "ragbits:connection-result" in callback.text

    scope_key = _scope_of(conn_user, conn_user)
    grant = asyncio.run(ConnectionGrantStore(db_conn).get_grant(scope_key, "google-calendar"))
    assert grant is not None
    assert grant.credential_data["access_token"] == "granted-access-token"
    assert grant.credential_data["refresh_token"] == "granted-refresh-token"
    # The callback route has no principal: the tenant reached the grant across the single-use state
    # row, so the write named its scope and a tenant erase can find the row (#282).
    with db_conn.read() as view:
        assert view.get(GRANTS, (scope_key, "google-calendar"))["tenant_id"] == conn_user

    listed = conn_client.get("/api/connections", headers=_bearer(conn_user)).json()["connections"]
    assert listed[0]["connected"] is True


# --- a consent screen the user narrowed ---------------------------------------------------------
#
# Google lets a user untick individual permissions and still approve. Storing that credential is the
# failure: the panel reports connected, every tool on the class is published to the model, and each
# one 403s at call time with nothing anywhere explaining why.


def _callback_with_granted_scope(conn_client, conn_user, scope: str | None):
    """Run a full authorize -> callback round trip whose token reports ``scope`` (None = omitted)."""
    payload = {
        "access_token": "granted-access-token",
        "refresh_token": "granted-refresh-token",
        "expires_in": 3600,
        "token_type": "Bearer",
    }
    if scope is not None:
        payload["scope"] = scope
    with respx.mock(assert_all_called=False) as respx_mock:
        respx_mock.post("https://oauth2.googleapis.com/token").mock(return_value=httpx.Response(200, json=payload))
        authorize = conn_client.get(
            "/api/connections/google-calendar/authorize",
            params={"return_to": "http://localhost:5173/"},
            headers=_bearer(conn_user),
        )
        state = authorize.json()["state"]
        return conn_client.get(f"/api/connections/callback?code=fake-code&state={state}")


def test_a_partial_grant_is_refused_and_names_the_missing_scope(conn_client, db_conn, conn_user):
    """The connection asks for calendar.events; the user approved only a narrower read scope."""
    callback = _callback_with_granted_scope(conn_client, conn_user, "https://www.googleapis.com/auth/calendar.readonly")

    assert callback.status_code == 200
    assert "calendar.events" in callback.text  # the popup says WHICH permission is missing
    assert "window.close()" not in callback.text  # a failure stays open so the user can read it
    # ...and nothing was stored, so the panel cannot report this as connected
    assert (
        asyncio.run(ConnectionGrantStore(db_conn).get_grant(_scope_of(conn_user, conn_user), "google-calendar")) is None
    )


def test_a_superset_grant_still_connects(conn_client, db_conn, conn_user):
    """A provider may report more than was asked for — a superset is accepted, not drift."""
    callback = _callback_with_granted_scope(
        conn_client,
        conn_user,
        "https://www.googleapis.com/auth/calendar.events https://www.googleapis.com/auth/drive.readonly",
    )

    assert "window.close()" in callback.text
    assert (
        asyncio.run(ConnectionGrantStore(db_conn).get_grant(_scope_of(conn_user, conn_user), "google-calendar"))
        is not None
    )


def test_a_provider_that_reports_no_scopes_still_connects(conn_client, db_conn, conn_user):
    """Not every provider echoes `scope`. Reading an absent list as "granted nothing" would refuse
    every working connection on those providers — the check applies only when granted is known."""
    callback = _callback_with_granted_scope(conn_client, conn_user, None)

    assert "window.close()" in callback.text
    assert (
        asyncio.run(ConnectionGrantStore(db_conn).get_grant(_scope_of(conn_user, conn_user), "google-calendar"))
        is not None
    )


def test_a_provider_that_reports_no_scopes_records_none_rather_than_the_declared_ones(conn_client, db_conn, conn_user):
    """Storing `self._scopes` here would record "the user granted everything this app declares" on
    the word of a provider that said nothing — and `resolve`'s scope check would then read that
    invention back as fact and pass forever, which is the 403-with-no-explanation it exists to
    catch. `None` is the honest answer, and degrades identically because `_missing_scopes` already
    treats unreported as "cannot tell"."""
    _callback_with_granted_scope(conn_client, conn_user, None)

    grant = asyncio.run(ConnectionGrantStore(db_conn).get_grant(_scope_of(conn_user, conn_user), "google-calendar"))
    assert grant is not None
    assert grant.credential_data["scopes"] is None
    # ...and the connection is still usable, which is the whole reason unreported stays permissive.
    assert conn_client.get("/api/connections", headers=_bearer(conn_user)).json()["connections"][0]["connected"] is True


def test_reconnecting_a_scope_short_grant_forces_a_fresh_consent_screen(conn_client, db_conn, conn_user):
    """The recovery path `resolve`'s scope check depends on.

    A grant that no longer covers the declared scopes reads as Disconnected, and Connect is the route
    back the panel offers — but the row is still there, still holding a refresh token. Keyed only on
    "is there a refresh token", the reconnect would ask for the same scopes with no `prompt`, leaving
    it to the provider whether the user is ever re-prompted; one that answered from its existing
    consent would return the same short token, `_require_granted_scopes` would refuse it again, and
    Connect would be a button that can only ever fail.
    """
    _seed_grant(db_conn, conn_user, refresh_token="have-refresh", scopes=["https://www.googleapis.com/auth/other"])

    resp = conn_client.get("/api/connections/google-calendar/authorize", headers=_bearer(conn_user))

    assert resp.status_code == 200
    assert "prompt=consent" in resp.json()["authorize_url"]


def test_the_popup_cannot_be_made_to_close_its_own_script_tag(conn_client, conn_user):
    """`json.dumps` escapes for a JSON document, not an HTML one: it passes `<` through, so a string
    containing `</script>` would close the tag it is inlined in and everything after it is markup.

    Nothing reaches this with attacker-controlled text today — but `GrantRefused` is a public seam
    that invites a resolver to write prose for the user, and a third-party resolver folding a
    provider's error body into that message is all it takes.
    """
    hostile = "no drive access </script><img src=x onerror=alert(1)>"

    html = _popup_result_response(
        connection_id="google-calendar", ok=False, origin="http://localhost:5173", reason=hostile
    ).body.decode()

    assert "</script><img" not in html  # neither in the postMessage payload...
    assert "<img" not in html  # ...nor in the escaped <p> body
    assert "\\u003c/script>" in html  # the payload still carries the text, inertly
    assert "alert(1)" in html  # ...and it is not silently truncated either


def test_callback_access_denied_writes_no_grant(conn_client, db_conn, conn_user):
    authorize = conn_client.get(
        "/api/connections/google-calendar/authorize",
        params={"return_to": "http://localhost:5173/"},
        headers=_bearer(conn_user),
    )
    state = authorize.json()["state"]

    callback = conn_client.get(f"/api/connections/callback?error=access_denied&state={state}")
    assert callback.status_code == 200  # renders the close page, never a 5xx

    assert _grant_rows_for(db_conn, _scope_of(conn_user, conn_user)) == []


def test_callback_invalid_state_explains_itself_without_writing_a_grant(conn_client, db_conn, conn_user):
    """A state that was never minted, already used, or has aged past its 10-minute TTL (a slow consent
    screen is enough) must not vanish silently: the popup stays open and says it can be retried, rather
    than closing itself and leaving the panel to report "not connected" with no explanation."""
    callback = conn_client.get("/api/connections/callback?code=x&state=never-minted-state-0123456789abcdef")
    assert callback.status_code == 200
    assert "window.close()" not in callback.text  # a failure does NOT auto-close
    assert "expired or was already used" in callback.text
    assert _grant_rows_for(db_conn, _scope_of(conn_user, conn_user)) == []


def test_disconnect_removes_grant(conn_client, db_conn, conn_user):
    _seed_grant(db_conn, conn_user)
    resp = conn_client.request("DELETE", "/api/connections/google-calendar", headers=_bearer(conn_user))
    assert resp.status_code == 200
    assert resp.json() == {"success": True}
    after = conn_client.get("/api/connections", headers=_bearer(conn_user)).json()["connections"]
    assert after[0]["connected"] is False


class _FakeDisconnectableResolver(_FakeInteractiveResolver):
    """The fake, plus the optional ``Disconnectable`` half: records what it was told, and can be
    made to fail so the route's promise — a disconnect that happened stays happened — is testable."""

    def __init__(self, *, fail: bool = False) -> None:
        super().__init__()
        self.fail = fail
        self.disconnects: list[tuple[str, str]] = []

    async def on_disconnect(self, *, scope_key: str, connection_id: str, store) -> None:
        self.disconnects.append((scope_key, connection_id))
        if self.fail:
            raise RuntimeError("the link store is down")


def _disconnectable_client(monkeypatch, tenant, db_conn, resolver):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("EMBED_SIGNING_SECRET", _EMBED_SECRET)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    catalog = {"fake": ConnectionSpec(id="fake", display_name="Fake", resolver=resolver)}
    app = build_fastapi_app(
        adapters={},
        db=db_conn,
        extensions=_with_identity({"connections": _catalog_extension(catalog)}),
    )
    return TestClient(app)


def test_disconnect_tells_a_disconnectable_resolver_after_the_grant_is_gone(monkeypatch, tenant, db_conn, conn_user):
    """The grant row is the store's to forget; whatever else the grant stood for is the resolver's,
    and it is told after the fact — grant or no grant, because a link can outlive its grant."""
    resolver = _FakeDisconnectableResolver()
    with _disconnectable_client(monkeypatch, tenant, db_conn, resolver) as client:
        # The fake keys its grant on the bare user id (see _FakeInteractiveResolver.scope_key_for).
        asyncio.run(
            ConnectionGrantStore(db_conn, tenant_id=conn_user).upsert_grant(
                scope_key=conn_user, connection_id="fake", credential_data={"token": "t"}, expires_at=None
            )
        )
        first = client.request("DELETE", "/api/connections/fake", headers=_bearer(conn_user))
        assert first.json() == {"success": True}
        assert resolver.disconnects == [(conn_user, "fake")]
        assert asyncio.run(ConnectionGrantStore(db_conn).get_grant(conn_user, "fake")) is None

        second = client.request("DELETE", "/api/connections/fake", headers=_bearer(conn_user))
        assert second.json() == {"success": False}  # nothing left to forget in the store...
        assert resolver.disconnects == [(conn_user, "fake"), (conn_user, "fake")]  # ...the resolver is still told


def test_a_failing_on_disconnect_does_not_undo_the_disconnect(monkeypatch, tenant, db_conn, conn_user, caplog):
    resolver = _FakeDisconnectableResolver(fail=True)
    with _disconnectable_client(monkeypatch, tenant, db_conn, resolver) as client:
        asyncio.run(
            ConnectionGrantStore(db_conn, tenant_id=conn_user).upsert_grant(
                scope_key=conn_user, connection_id="fake", credential_data={"token": "t"}, expires_at=None
            )
        )
        with caplog.at_level("ERROR"):
            resp = client.request("DELETE", "/api/connections/fake", headers=_bearer(conn_user))
    assert resp.status_code == 200
    assert resp.json() == {"success": True}
    assert asyncio.run(ConnectionGrantStore(db_conn).get_grant(conn_user, "fake")) is None
    assert "on_disconnect failed" in caplog.text


def test_list_reports_a_non_connectable_connection_as_not_connectable(monkeypatch, tenant, db_conn, conn_user):
    """The widget renders a Connect/Disconnect button for anything it lists — and both routes 404 for a
    connection with no consent flow. Without this flag it cannot tell, so it offers an action the API
    refuses. `connected` and `connectable` are different questions."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("EMBED_SIGNING_SECRET", _EMBED_SECRET)
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", "http://localhost:5173")
    monkeypatch.setenv("TEST_STATIC_TOOL_KEY", "sk-configured")
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    catalog = {
        "static-tool": ConnectionSpec(
            id="static-tool",
            display_name="Static tool",
            description=None,
            resolver=StaticApiKeyResolver(env_var="TEST_STATIC_TOOL_KEY"),
        )
    }
    app = build_fastapi_app(
        adapters={},
        db=db_conn,
        extensions=_with_identity({"web": WebChannel().extension(), "connections": _catalog_extension(catalog)}),
    )
    with TestClient(app) as client:
        row = client.get("/api/connections", headers=_bearer(conn_user)).json()["connections"][0]
    assert row["connected"] is True  # the env var is set, so it *is* usable
    assert row["connectable"] is False  # ...but there is nothing for the user to click


def test_disconnect_non_connectable_connection_404(monkeypatch, tenant, db_conn, conn_user):
    """A connection with no consent flow has no grant to forget either. `authorize` already 404s for
    one; `disconnect` must give the same answer to the same question, not a cheerful success:false."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("EMBED_SIGNING_SECRET", _EMBED_SECRET)
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", "http://localhost:5173")
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    catalog = {
        "static-tool": ConnectionSpec(
            id="static-tool",
            display_name="Static tool",
            description=None,
            resolver=StaticApiKeyResolver(env_var="TEST_STATIC_TOOL_KEY"),
        )
    }
    app = build_fastapi_app(
        adapters={},
        db=db_conn,
        extensions=_with_identity({"web": WebChannel().extension(), "connections": _catalog_extension(catalog)}),
    )
    with TestClient(app) as client:
        resp = client.request("DELETE", "/api/connections/static-tool", headers=_bearer(conn_user))
    assert resp.status_code == 404


# --- one consent for several connections (BundleConnectable) ------------------------------------


_CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.events"
_GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.readonly", "https://www.googleapis.com/auth/gmail.compose"]
_DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.file"


@pytest.fixture
def bundle_client(monkeypatch, tenant, db_conn):
    """The travel examples' shape: three Google connections on one client, plus a fourth gated on a
    role the embed principal never holds and a fifth with no consent flow at all."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("EMBED_SIGNING_SECRET", _EMBED_SECRET)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setenv("BASE_URL", "http://localhost:8100")
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", "http://localhost:5173")
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    ext = connections_catalog()
    ext.add("google-calendar", display_name="Google Calendar", resolver=_resolver([_CALENDAR_SCOPE]))
    ext.add("google-gmail", display_name="Gmail", resolver=_resolver(_GMAIL_SCOPES))
    ext.add("google-drive", display_name="Google Drive", resolver=_resolver([_DRIVE_SCOPE]))
    ext.add("google-admin", display_name="Admin", resolver=_resolver(["admin"]), required_role="admins")
    ext.add("catalog", display_name="Catalog", resolver=StaticApiKeyResolver(env_var="CATALOG_KEY"))
    app = build_fastapi_app(
        adapters={}, db=db_conn, extensions=_with_identity({"web": WebChannel().extension(), "connections": ext})
    )
    with TestClient(app) as client:
        yield client


def _merged_callback(bundle_client, conn_user, scope: str | None, *, error: str | None = None):
    """authorize-all -> callback, with the token endpoint reporting ``scope`` (None = omitted)."""
    payload = {"access_token": "merged-access", "refresh_token": "merged-refresh", "expires_in": 3600}
    if scope is not None:
        payload["scope"] = scope
    with respx.mock(assert_all_called=False) as respx_mock:
        respx_mock.post("https://oauth2.googleapis.com/token").mock(return_value=httpx.Response(200, json=payload))
        authorize = bundle_client.get(
            "/api/connections/authorize-all", params={"return_to": "http://localhost:5173/"}, headers=_bearer(conn_user)
        )
        assert authorize.status_code == 200
        state = authorize.json()["state"]
        query = f"error={error}&state={state}" if error else f"code=fake-code&state={state}"
        return bundle_client.get(f"/api/connections/callback?{query}")


def _connected_ids(bundle_client, conn_user) -> set[str]:
    listing = bundle_client.get("/api/connections", headers=_bearer(conn_user)).json()
    return {row["id"] for row in listing["connections"] if row["connected"]}


def test_connect_all_names_the_bundleable_pending_connections_and_nothing_else(bundle_client, conn_user):
    """The gated one (no role) and the static one (no consent flow) are not in a merged consent."""
    listing = bundle_client.get("/api/connections", headers=_bearer(conn_user)).json()
    assert listing["connect_all"] == ["google-calendar", "google-gmail", "google-drive"]


def test_connect_all_is_empty_when_only_one_connection_is_left(bundle_client, db_conn, conn_user):
    """One pending connection is its own Connect; a merged flow over it would only relax the
    partial-consent rule for no gain."""
    _seed_grant(db_conn, conn_user, "google-calendar", scopes=[_CALENDAR_SCOPE])
    _seed_grant(db_conn, conn_user, "google-gmail", scopes=_GMAIL_SCOPES)
    listing = bundle_client.get("/api/connections", headers=_bearer(conn_user)).json()
    assert listing["connect_all"] == []
    assert bundle_client.get("/api/connections/authorize-all", headers=_bearer(conn_user)).status_code == 409


def test_authorize_all_asks_for_the_union_of_scopes_with_consent_forced(bundle_client, db_conn, conn_user):
    response = bundle_client.get("/api/connections/authorize-all", headers=_bearer(conn_user))
    assert response.status_code == 200
    params = parse_qs(urlsplit(response.json()["authorize_url"]).query)
    assert params["scope"] == [" ".join([_CALENDAR_SCOPE, *_GMAIL_SCOPES, _DRIVE_SCOPE])]  # not the gated one's
    assert params["prompt"] == ["consent"]
    assert "include_granted_scopes" not in params
    with db_conn.read() as view:
        row = view.get(OAUTH_STATES, (response.json()["state"],))
    assert row["connection_ids"] == ["google-calendar", "google-gmail", "google-drive"]
    assert row["connection_id"] == "google-calendar"


def test_authorize_all_requires_auth(bundle_client):
    assert bundle_client.get("/api/connections/authorize-all").status_code == 401


def test_a_merged_consent_stores_one_grant_per_connection(bundle_client, db_conn, conn_user):
    callback = _merged_callback(bundle_client, conn_user, " ".join([_CALENDAR_SCOPE, *_GMAIL_SCOPES, _DRIVE_SCOPE]))

    assert "window.close()" in callback.text
    assert '"connectionId": "*"' in callback.text
    assert _connected_ids(bundle_client, conn_user) == {"google-calendar", "google-gmail", "google-drive"}
    store = ConnectionGrantStore(db_conn)
    for connection_id in ("google-calendar", "google-gmail", "google-drive"):
        grant = asyncio.run(store.get_grant(_scope_of(conn_user, conn_user), connection_id))
        assert grant is not None
        assert grant.credential_data["refresh_token"] == "merged-refresh"
    # Each is now an ordinary connection: disconnecting one leaves the others alone.
    assert bundle_client.delete("/api/connections/google-gmail", headers=_bearer(conn_user)).status_code == 200
    assert _connected_ids(bundle_client, conn_user) == {"google-calendar", "google-drive"}


def test_a_merged_consent_the_user_narrowed_connects_what_it_covers(bundle_client, conn_user):
    """Gmail unticked on the merged screen: Calendar and Drive connect, Gmail is named and stays
    disconnected with its own Connect — not refused wholesale as a single narrowed consent is."""
    callback = _merged_callback(bundle_client, conn_user, f"{_CALENDAR_SCOPE} {_DRIVE_SCOPE}")

    assert "window.close()" not in callback.text  # stays open: the note is the only place this is said
    assert "Gmail" in callback.text
    assert '"ok": true' in callback.text  # the panel still refetches
    assert _connected_ids(bundle_client, conn_user) == {"google-calendar", "google-drive"}
    listing = bundle_client.get("/api/connections", headers=_bearer(conn_user)).json()
    assert listing["connect_all"] == []  # one left; its own Connect is the route now


def test_a_merged_consent_declined_connects_nothing(bundle_client, conn_user):
    callback = _merged_callback(bundle_client, conn_user, None, error="access_denied")

    assert '"ok": false' in callback.text
    assert _connected_ids(bundle_client, conn_user) == set()


def test_a_merged_consent_on_a_provider_reporting_no_scopes_connects_every_member(bundle_client, conn_user):
    """The single flow's rule, applied per member: unreported is "cannot tell", not "granted nothing"."""
    _merged_callback(bundle_client, conn_user, None)
    assert _connected_ids(bundle_client, conn_user) == {"google-calendar", "google-gmail", "google-drive"}


def test_a_bundle_refuses_a_member_it_cannot_merge_with(google_creds):
    """A different client under the same key is a bug in the grouping, not a degradation."""
    google = _resolver(["a"])
    other = OAuth2Resolver(provider=GOOGLE, scopes=["b"], client_id="another-client", client_secret="s")
    assert google.bundle_key() != other.bundle_key()
    with pytest.raises(TypeError):
        asyncio.run(google.begin_bundle_authorize(members={"a": google, "b": other}, scope_key="k", store=None))


def test_a_state_row_minted_before_merged_consents_reads_as_one_connection():
    pending = PendingAuthorization(scope_key="k", connection_id="google-calendar", tenant_id=None, return_to=None)
    assert pending.connection_ids == ("google-calendar",)


# --- the Pydantic edge (per-turn tool assembly) ----------------------------------------


class _FakeCalendarTools:
    def __init__(self, access_token: str) -> None:
        self.token = access_token

    async def do_thing(self, x: str) -> str:
        """A tool."""
        return x

    async def _private(self) -> None:  # must not become a tool
        ...


def _scope_of(user_id: str, tenant_id: str = "t") -> str:
    """The grant key a resolver will look this identity up under.

    Asked of the resolver rather than spelled out, so a fixture cannot drift from the production
    key format — which is exactly what let the tenant-collision bug sit unnoticed: every test
    seeded and read the same bare `user_id`, so no test could tell a tenant-qualified key from an
    unqualified one.
    """
    return _resolver().scope_key_for(user_id=user_id, tenant_id=tenant_id)


def _user_context(user_id: str) -> UserContext:
    return UserContext(tenant_id="t", conversation_id="c", user_id=user_id)


def _app_with_fake_tools(db=None):
    conns = connections_catalog()
    conns.add("google-calendar", display_name="Google Calendar", resolver=_resolver())
    conns.tools("google-calendar")(_FakeCalendarTools)
    if db is not None:
        conns._db = db  # the app lifespan normally captures app.state.db; no lifespan here
    return conns


@pytest.fixture
def google_creds(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-client-secret")


async def test_pydantic_no_grant_is_empty(db_conn, conn_user, google_creds):
    from rb2.adapters.pydantic import build_tools

    assert await _under_capability(_app_with_fake_tools(db_conn), _user_context(conn_user), build_tools) == []
    assert await _under_capability(_app_with_fake_tools(db_conn), None, build_tools) == []


async def test_pydantic_exposes_public_async_methods(db_conn, conn_user, google_creds):
    from rb2.adapters.pydantic import build_tools

    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=_scope_of(conn_user),
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="live-token"),
        expires_at=_future(hours=1),
    )
    toolsets = await _under_capability(_app_with_fake_tools(db_conn), _user_context(conn_user), build_tools)
    assert len(toolsets) == 1
    # Qualified by its connection, in core — so the same name is what every SDK shows the model.
    assert set(toolsets[0].tools) == {"google-calendar__do_thing"}  # self + _private excluded


async def test_pydantic_refreshes_expired_token(db_conn, conn_user, google_creds):
    from rb2.adapters.pydantic import build_tools

    store = ConnectionGrantStore(db_conn)
    await store.upsert_grant(
        scope_key=_scope_of(conn_user),
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="stale-token", refresh_token="refresh-1"),
        expires_at=_future(hours=-1),  # expired -> must refresh
    )
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.post("https://oauth2.googleapis.com/token").mock(
            return_value=httpx.Response(200, json={"access_token": "fresh-token", "expires_in": 3600})
        )
        toolsets = await _under_capability(_app_with_fake_tools(db_conn), _user_context(conn_user), build_tools)
    assert len(toolsets) == 1
    refreshed = await store.get_grant(_scope_of(conn_user), "google-calendar")
    assert refreshed is not None
    assert refreshed.credential_data["access_token"] == "fresh-token"
    assert refreshed.credential_data["refresh_token"] == "refresh-1"  # preserved
    assert refreshed.is_expired is False


async def test_pydantic_skips_when_refresh_fails(db_conn, conn_user, google_creds):
    from rb2.adapters.pydantic import build_tools

    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=_scope_of(conn_user),
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="stale-token", refresh_token="revoked-refresh"),
        expires_at=_future(hours=-1),
    )
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.post("https://oauth2.googleapis.com/token").mock(
            return_value=httpx.Response(400, json={"error": "invalid_grant"})
        )
        toolsets = await _under_capability(_app_with_fake_tools(db_conn), _user_context(conn_user), build_tools)
    assert toolsets == []  # revoked connection is skipped, never raised


class _BrokenTools:
    """A connection-tools class whose constructor always fails — simulates a bug in a third-party
    tool class, to prove one broken connection can't take down an unrelated one."""

    def __init__(self, access_token: str) -> None:
        raise RuntimeError("boom")

    async def do_broken_thing(self) -> str:  # pragma: no cover - never reached
        return "unreachable"


class _WorkingTools:
    def __init__(self, access_token: str) -> None:
        self.token = access_token

    async def do_working_thing(self, x: str) -> str:
        """A tool."""
        return x


def _app_with_broken_and_working_tools(db):
    conns = connections_catalog()
    conns._db = db
    conns.add("broken", display_name="Broken", resolver=_resolver())
    conns.add("working", display_name="Working", resolver=_resolver())
    conns.tools("broken")(_BrokenTools)
    conns.tools("working")(_WorkingTools)
    return conns


async def test_pydantic_isolates_a_broken_connection(db_conn, conn_user, google_creds):
    """A connection whose tool class raises on construction must not fail the whole turn — every
    OTHER connected connection still has to produce a usable toolset."""
    from rb2.adapters.pydantic import build_tools

    store = ConnectionGrantStore(db_conn)
    for connection_id in ("broken", "working"):
        await store.upsert_grant(
            scope_key=_scope_of(conn_user),
            connection_id=connection_id,
            credential_data=_credential_data(),
            expires_at=_future(hours=1),
        )
    toolsets = await _under_capability(
        _app_with_broken_and_working_tools(db_conn), _user_context(conn_user), build_tools
    )
    assert len(toolsets) == 1
    assert set(toolsets[0].tools) == {"working__do_working_thing"}


async def test_pydantic_static_api_key_tool(monkeypatch, db_conn, conn_user):
    """The non-interactive path end to end: no grant row anywhere, just a configured env var."""
    from rb2.adapters.pydantic import build_tools

    class _StaticTool:
        def __init__(self, api_key: str) -> None:
            self.api_key = api_key

        async def geocode(self, address: str) -> str:
            """A tool."""
            return f"{address} via {self.api_key}"

    monkeypatch.setenv("TEST_STATIC_TOOL_KEY", "sk-configured")
    conns = connections_catalog()
    conns._db = db_conn
    conns.add("maps", display_name="Maps", resolver=StaticApiKeyResolver(env_var="TEST_STATIC_TOOL_KEY"))
    conns.tools("maps")(_StaticTool)

    toolsets = await _under_capability(conns, _user_context(conn_user), build_tools)
    assert len(toolsets) == 1
    assert set(toolsets[0].tools) == {"maps__geocode"}


# --- the OpenAI edge (, same core resolution, different render) ----------------


async def test_openai_empty_without_grant(db_conn, conn_user, google_creds):
    from rb2.adapters.openai import build_tools

    assert await _under_capability(_app_with_fake_tools(db_conn), _user_context(conn_user), build_tools) == []
    assert await _under_capability(_app_with_fake_tools(db_conn), None, build_tools) == []


async def test_openai_wraps_methods_as_function_tools(db_conn, conn_user, google_creds):
    """The OpenAI edge turns each connected tool method into an ``agents`` FunctionTool that attaches
    to an Agent — the executable check that a connection reaches an OpenAI run, not just Pydantic."""
    from agents import Agent
    from rb2.adapters.openai import build_tools

    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=_scope_of(conn_user),
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="live-token"),
        expires_at=_future(hours=1),
    )
    tools = await _under_capability(_app_with_fake_tools(db_conn), _user_context(conn_user), build_tools)
    assert [t.name for t in tools] == ["google-calendar__do_thing"]  # qualified by its connection
    assert "x" in tools[0].params_json_schema.get("properties", {})  # schema inferred from the handler
    # list invariance: list[FunctionTool] is runtime-valid for the Agent's tools union.
    agent = Agent(name="t", instructions="", model="gpt-4o-mini", tools=tools)  # ty: ignore[invalid-argument-type]
    assert "google-calendar__do_thing" in {t.name for t in agent.tools}


async def test_openai_connection_tools_do_not_collide_across_connections(db_conn, conn_user, google_creds):
    """Method names are only unique *within* a tool class. The OpenAI edge flattens every connection
    into one tool list, so two connections that happen to expose the same method name (here both
    `do_thing`) must still arrive as two distinct tools — otherwise the model sees one and silently
    reaches the wrong provider. Claude namespaces its shared MCP server the same way; Pydantic AI
    doesn't need to, since each connection gets its own toolset."""
    from rb2.adapters.openai import build_tools

    conns = connections_catalog()
    conns._db = db_conn
    store = ConnectionGrantStore(db_conn)
    for connection_id in ("google-calendar", "google-drive"):
        conns.add(connection_id, display_name=connection_id, resolver=_resolver())
        conns.tools(connection_id)(_FakeCalendarTools)
        await store.upsert_grant(
            scope_key=_scope_of(conn_user),
            connection_id=connection_id,
            credential_data=_credential_data(access_token="live-token"),
            expires_at=_future(hours=1),
        )

    tools = await _under_capability(conns, _user_context(conn_user), build_tools)
    assert sorted(t.name for t in tools) == ["google-calendar__do_thing", "google-drive__do_thing"]


# --- the Claude edge (: same core resolution, wrapped as an in-process MCP server) -


async def test_claude_empty_without_grant(db_conn, conn_user, google_creds):
    from rb2.adapters.claude import build_tools

    assert await _under_capability(_app_with_fake_tools(db_conn), _user_context(conn_user), build_tools) == (None, [])
    assert await _under_capability(_app_with_fake_tools(db_conn), None, build_tools) == (None, [])


async def test_claude_wraps_methods_as_namespaced_mcp_tools(db_conn, conn_user, google_creds):
    """The Claude edge wraps each connected tool method as a namespaced in-process MCP tool and
    returns its ``mcp__capabilities__<conn>__<tool>`` allowed_tools identifier — the proof a
    connection reaches a Claude turn, the same core resolution the other two SDKs use."""
    from rb2.adapters.claude import build_tools

    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=_scope_of(conn_user),
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="live-token"),
        expires_at=_future(hours=1),
    )
    server, allowed = await _under_capability(_app_with_fake_tools(db_conn), _user_context(conn_user), build_tools)
    assert server is not None
    assert allowed == ["mcp__capabilities__google-calendar__do_thing"]


async def test_claude_tool_handler_returns_is_error_on_bad_args():
    """A hallucinated/malformed model call (wrong kwargs) comes back as a tool error, not an exception
    that breaks the Claude turn — the raw MCP handler has no SDK-level tool-error handling of its own.
    No DB: exercises the wrapper directly."""
    from rb2.adapters.claude.connected_tools import _as_sdk_tool
    from rb2.connections.tools import bind, describe_tools

    instance = _FakeCalendarTools("tok")
    described = next(s for s in describe_tools(_FakeCalendarTools, "google-calendar") if s.method_name == "do_thing")
    sdk_tool, _ = _as_sdk_tool(bind(described, instance))

    assert await sdk_tool.handler({"x": "hi"}) == {"content": [{"type": "text", "text": "hi"}]}

    bad = await sdk_tool.handler({"wrong_kwarg": "boom"})  # do_thing has no such parameter
    assert bad["is_error"] is True
    assert "failed" in bad["content"][0]["text"]


def test_fastapi_refuses_to_start_on_an_untypeable_tool_class(monkeypatch, tenant):
    """A tool whose parameter can't be described is an app-author bug, and it is caught at boot —
    naming the method and the parameter. Left to run time the same mistake surfaces far from its
    cause: a tool the model was never offered, or an argument typed as the wrong thing."""
    import rb2

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-client-secret")

    class _Untypeable:
        def __init__(self, access_token: str) -> None: ...

        async def do_thing(self, x) -> str:  # no annotation
            """A tool."""
            return str(x)

    app = rb2.create_app()
    conns = connections_catalog()
    conns.add("google-calendar", display_name="Google Calendar", resolver=_resolver())
    conns.tools("google-calendar")(_Untypeable)
    app.use(conns)

    with pytest.raises(ValueError, match="no type annotation"):
        app.fastapi(adapters={})


async def test_claude_empty_allowed_tools_stays_empty_when_a_connection_attaches(db_conn, conn_user, google_creds):
    """``allowed_tools`` is an allowlist, and an *empty* one means "no allowlist" — the SDK only passes
    --allowedTools when the list is non-empty. Filling an empty list with just the connection tools
    would flip "every tool is permitted" into "only these are", silently disabling the model's
    built-in tools the moment a user connects something."""
    from rb2.adapters.claude import ClaudeAgentAdapter, build_tools

    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=_scope_of(conn_user),
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="live-token"),
        expires_at=_future(hours=1),
    )
    _, allowed = await _under_capability(_app_with_fake_tools(db_conn), _user_context(conn_user), build_tools)
    assert allowed  # the connection did resolve tools

    default = ClaudeAgentAdapter(model="claude-x")
    assert default.allowed_tools == []  # no allowlist configured -> must stay that way

    restricted = ClaudeAgentAdapter(model="claude-x", allowed_tools=["WebSearch"])
    assert [*restricted.allowed_tools, *allowed] == ["WebSearch", *allowed]  # an existing one is extended


async def test_resolve_skips_a_connection_when_the_identity_has_no_scope_key(db_conn, conn_user, google_creds):
    """A missing user_id must not become the empty-string scope_key: that is a real, valid lookup key,
    so any grant ever written under an empty scope would be handed to whoever showed up with no
    identity at all."""
    from rb2.connections.tools import resolve_connected_tools

    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key="",  # a grant under the empty scope
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="live-token"),
        expires_at=_future(hours=1),
    )
    try:
        anonymous = UserContext(tenant_id="t", conversation_id="c", user_id=None)
        assert await resolve_connected_tools(_app_with_fake_tools(db_conn), anonymous) == []
    finally:
        # The empty scope_key is shared, not per-test-unique — remove the trap for other tests.
        with db_conn.write_sync() as txn:
            txn.delete(GRANTS, ("", "google-calendar"))


# --- write once, runs on three: the same tool class surfaces through every adapter's renderer ----


async def _pydantic_surface(app, user_context) -> set[str]:
    from rb2.adapters.pydantic import build_tools

    toolsets = await _under_capability(app, user_context, build_tools)
    return {name.rsplit("__", 1)[-1] for toolset in toolsets for name in toolset.tools}


async def _openai_surface(app, user_context) -> set[str]:
    from rb2.adapters.openai import build_tools

    tools = await _under_capability(app, user_context, build_tools)
    return {tool.name.rsplit("__", 1)[-1] for tool in tools}  # strip the <connection_id>__ prefix


async def _claude_surface(app, user_context) -> set[str]:
    from rb2.adapters.claude import build_tools

    _, allowed = await _under_capability(app, user_context, build_tools)
    return {name.rsplit("__", 1)[-1] for name in allowed}  # strip the mcp__capabilities__<conn>__ prefix


@pytest.mark.parametrize(
    "surface",
    [_pydantic_surface, _openai_surface, _claude_surface],
    ids=["pydantic", "openai", "claude"],
)
async def test_same_tool_class_surfaces_through_every_adapter(surface, db_conn, conn_user, google_creds):
    """One connection, one tool class, resolved once in core — and its ``do_thing`` method surfaces as
    a callable tool through each SDK's renderer. The executable proof of the whole exercise."""
    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=_scope_of(conn_user),
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="live-token"),
        expires_at=_future(hours=1),
    )
    assert await surface(_app_with_fake_tools(db_conn), _user_context(conn_user)) == {"do_thing"}


class _EveryShapeTools:
    """One method per parameter shape core claims to support. If core says yes, all three adapters
    must be able to render it — that is the entire promise of the boot gate."""

    def __init__(self, access_token: str) -> None:
        self.token = access_token

    async def primitives(self, s: str, i: int, f: float, b: bool) -> str:
        """Primitives.

        Args:
            s: A string.
        """
        return s

    async def arrays(self, tags: list[str]) -> str:
        """Arrays."""
        return ",".join(tags)

    async def choices(self, kind: Literal["a", "b"] = "a") -> str:
        """A Literal, with a default."""
        return kind

    async def optionals(self, note: str | None = None) -> str:
        """An optional."""
        return note or ""


async def test_every_shape_core_accepts_can_be_rendered_by_every_adapter(db_conn, conn_user, google_creds):
    """The test whose absence let a real bug ship: core accepted a `dict` parameter and OpenAI's
    `function_tool` then raised `UserError` on it at run time — a class that passed the boot gate and
    died on one SDK. Nothing asserted that what core validates is what the adapters can actually serve.

    So: take one class covering every shape core permits, and build it through all three edges. If core
    widens its contract again, this fails before the PR does.
    """
    from rb2.adapters.claude import build_tools as claude_tools
    from rb2.adapters.openai import build_tools as openai_tools
    from rb2.adapters.pydantic import build_tools as pydantic_toolsets
    from rb2.connections.tools import validation_errors

    assert validation_errors({"google-calendar": _EveryShapeTools}) == []  # core says: servable

    app = connections_catalog()
    app._db = db_conn
    app.add("google-calendar", display_name="Cal", resolver=_resolver())
    app.tools("google-calendar")(_EveryShapeTools)
    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=_scope_of(conn_user),
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="live-token"),
        expires_at=_future(hours=1),
    )
    user = _user_context(conn_user)
    expected = {"primitives", "arrays", "choices", "optionals"}

    toolsets = await _under_capability(app, user, pydantic_toolsets)
    assert {name.rsplit("__", 1)[-1] for ts in toolsets for name in ts.tools} == expected

    tools = await _under_capability(app, user, openai_tools)  # this is where `dict` used to blow up
    assert {t.name.rsplit("__", 1)[-1] for t in tools} == expected

    server, allowed = await _under_capability(app, user, claude_tools)
    assert server is not None
    assert {name.rsplit("__", 1)[-1] for name in allowed} == expected


async def test_claude_tools_carry_the_argument_descriptions(db_conn, conn_user, google_creds):
    """Pydantic AI and OpenAI harvest per-argument docs from the docstring themselves; Claude reads
    core's schema verbatim. Without this, the same tool class hands Claude's model materially less."""
    from rb2.adapters.claude.connected_tools import _as_sdk_tool
    from rb2.connections.tools import resolve_connected_tools

    app = connections_catalog()
    app._db = db_conn
    app.add("google-calendar", display_name="Cal", resolver=_resolver())
    app.tools("google-calendar")(_EveryShapeTools)
    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=_scope_of(conn_user),
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="live-token"),
        expires_at=_future(hours=1),
    )
    resolved = await resolve_connected_tools(app, _user_context(conn_user))
    spec = next(s for s in resolved[0].specs if s.method_name == "primitives")
    sdk_tool, _ = _as_sdk_tool(spec)
    assert sdk_tool.input_schema["properties"]["s"]["description"] == "A string."


async def test_a_resolver_that_raises_does_not_take_down_the_other_connections(db_conn, conn_user, google_creds):
    """`scope_key_for` is a third-party protocol method like any other. A bug in one connection's
    resolver must not kill the turn for every other connection — the same isolation the constructor
    path already had."""
    from rb2.adapters.pydantic import build_tools
    from rb2.connections.tools import resolve_connected_tools

    class _ExplodingResolver:
        def scope_key_for(self, *, user_id: str, tenant_id: str) -> str:
            raise RuntimeError("a bug in someone's resolver")

        async def resolve(self, grant, *, store, scope_key, connection_id) -> str | None:
            return "never reached"

    app = connections_catalog()
    app._db = db_conn
    app.add("broken", display_name="Broken", resolver=_ExplodingResolver())
    app.tools("broken")(_FakeCalendarTools)
    app.add("google-calendar", display_name="Cal", resolver=_resolver())
    app.tools("google-calendar")(_FakeCalendarTools)
    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=_scope_of(conn_user),
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="live-token"),
        expires_at=_future(hours=1),
    )

    resolved = await resolve_connected_tools(app, _user_context(conn_user))
    assert [tool.connection_id for tool in resolved] == ["google-calendar"]  # the healthy one survives
    assert await _under_capability(app, _user_context(conn_user), build_tools)  # and the turn still gets tools


# --- two connections, one method name: the collision every adapter used to get wrong ------------


async def _app_with_two_colliding_connections(db_conn, conn_user):
    """Two connections whose tool classes both expose ``do_thing`` — legal, since a method name is
    only ever unique *within* a class."""
    app = connections_catalog()
    app._db = db_conn
    store = ConnectionGrantStore(db_conn)
    for connection_id in ("google-calendar", "google-drive"):
        app.add(connection_id, display_name=connection_id, resolver=_resolver())
        app.tools(connection_id)(_FakeCalendarTools)
        await store.upsert_grant(
            scope_key=_scope_of(conn_user),
            connection_id=connection_id,
            credential_data=_credential_data(access_token="live-token"),
            expires_at=_future(hours=1),
        )
    return app


async def test_pydantic_survives_two_connections_sharing_a_method_name(db_conn, conn_user, google_creds):
    """A FunctionToolset *groups* tools; it does not namespace them. Pydantic AI merges every toolset
    into one flat name set for the model and raises ``UserError`` on a collision — killing the entire
    turn, including tools that have nothing to do with connections. So the toolsets must be built with
    core's qualified names, and this drives a real Agent to prove the merge actually happens."""
    from pydantic_ai import Agent
    from pydantic_ai.models.test import TestModel
    from rb2.adapters.pydantic import build_tools

    app = await _app_with_two_colliding_connections(db_conn, conn_user)
    toolsets = await _under_capability(app, _user_context(conn_user), build_tools)
    assert len(toolsets) == 1  # one toolset carries the whole capability set — grouping buys nothing

    agent = Agent(TestModel(), toolsets=toolsets)
    result = await agent.run("go")  # raised UserError before the tools were qualified
    assert result.output is not None


async def test_openai_two_connections_sharing_a_method_name_stay_distinct(db_conn, conn_user, google_creds):
    """The OpenAI edge flattens every connection into one list, so an unqualified name would collide
    into a single tool and the model would silently reach the wrong provider."""
    from rb2.adapters.openai import build_tools

    app = await _app_with_two_colliding_connections(db_conn, conn_user)
    tools = await _under_capability(app, _user_context(conn_user), build_tools)
    assert sorted(t.name for t in tools) == ["google-calendar__do_thing", "google-drive__do_thing"]


async def test_claude_two_connections_sharing_a_method_name_stay_distinct(db_conn, conn_user, google_creds):
    """Both connections share one in-process MCP server, so the same collision applies there."""
    from rb2.adapters.claude import build_tools

    app = await _app_with_two_colliding_connections(db_conn, conn_user)
    server, allowed = await _under_capability(app, _user_context(conn_user), build_tools)
    assert server is not None
    assert sorted(allowed) == [
        "mcp__capabilities__google-calendar__do_thing",
        "mcp__capabilities__google-drive__do_thing",
    ]


# --- RAGBITS_AUTH_DISABLED must not bypass connections, even with real credentials configured -


def test_connections_reject_when_auth_disabled_even_with_credentials_configured(monkeypatch, tenant, db_conn):
    """Without this guard, every anonymous caller would share the synthetic 'dev' principal's
    connection grants — whoever completed Google consent would expose their real Calendar access to
    every other visitor. This must 503 regardless of Depends(get_principal) succeeding via the dev
    bypass."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setenv("BASE_URL", "http://localhost:8100")
    catalog = {
        "google-calendar": ConnectionSpec(id="google-calendar", display_name="Google Calendar", resolver=_resolver())
    }
    app = build_fastapi_app(
        adapters={},
        db=db_conn,
        extensions=_with_identity({"web": WebChannel().extension(), "connections": _catalog_extension(catalog)}),
    )
    with TestClient(app) as client:
        assert client.get("/api/connections").status_code == 503
        assert client.get("/api/connections/google-calendar/authorize").status_code == 503
        assert client.request("DELETE", "/api/connections/google-calendar").status_code == 503


# --- the callback degrades gracefully on unexpected failures -----------------------------------


def test_callback_unexpected_failure_closes_gracefully(conn_client, db_conn, conn_user, monkeypatch):
    """A transient/unexpected failure mid-callback (not one of the anticipated 4xx/declined paths)
    must still render the popup-closing page, never a raw 500 inside the popup."""
    from rb2.connections import OAuth2Resolver

    authorize = conn_client.get(
        "/api/connections/google-calendar/authorize",
        params={"return_to": "http://localhost:5173/"},
        headers=_bearer(conn_user),
    )
    state = authorize.json()["state"]

    async def _boom(self, **kwargs):
        raise RuntimeError("simulated unexpected failure")

    monkeypatch.setattr(OAuth2Resolver, "handle_callback", _boom)

    callback = conn_client.get(f"/api/connections/callback?code=fake-code&state={state}")
    assert callback.status_code == 200
    assert "Something went wrong" in callback.text  # a graceful page, never a raw 500 in the popup

    assert _grant_rows_for(db_conn, _scope_of(conn_user, conn_user)) == []


# --- connection_credential: the credential seam for an app bringing its own client ----------------
#
# `resolve_connected_tools` only visits connections that registered a tool class, so an application
# whose own pre-existing client already knows how to call the provider had no way to reach the token
# it just made the user grant. These cover the escape hatch that fixes that.


def _catalog_without_tools(db, resolver=None):
    """A declared connection with NO tool class — the case `resolve_connected_tools` cannot serve.

    `resolver` overrides the default (scopes `["s"]`) for the tests that need the app's declared
    scopes to differ from what a grant recorded.
    """
    conns = connections_catalog()
    conns.add(
        "google-calendar",
        display_name="Google Calendar",
        resolver=resolver or _resolver(),
        credential_only=True,
    )
    conns._db = db  # the app lifespan normally captures app.state.db; no lifespan here
    return conns


async def test_connection_credential_returns_the_granted_token(db_conn, conn_user, google_creds):
    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=_scope_of(conn_user),
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="live-token"),
        expires_at=_future(hours=1),
    )

    token = await connection_credential(_catalog_without_tools(db_conn), "google-calendar", _user_context(conn_user))

    assert token == "live-token"


async def test_connection_credential_refreshes_an_expired_grant(db_conn, conn_user, google_creds, monkeypatch):
    """The stale token must never be handed out — `resolve` refreshes and persists first."""
    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=_scope_of(conn_user),
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="stale", refresh_token="refresh-me"),
        expires_at=_future(hours=-1),
    )

    async def _refreshed(self, form: dict) -> NormalizedToken:
        assert form["grant_type"] == "refresh_token"
        return NormalizedToken(
            access_token="fresh-token", refresh_token=None, token_type="Bearer", expires_in=3600, scopes=["s"]
        )

    monkeypatch.setattr(OAuth2Resolver, "_request_token", _refreshed)

    token = await connection_credential(_catalog_without_tools(db_conn), "google-calendar", _user_context(conn_user))

    assert token == "fresh-token"


async def test_a_mid_turn_refresh_records_the_turns_tenant_on_the_grant(db_conn, conn_user, google_creds, monkeypatch):
    """The turn path writes grants too, and it is the only write path with no principal behind it —
    the tenant comes off ``UserContext`` instead (#282). Seeded here through a tenant-less store, so
    what is pinned is also the repair: a row predating the field acquires its tenant on the next
    write from a caller that knows one, which is what keeps a tenant erase able to reach it."""
    scope_key = _scope_of(conn_user)
    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=scope_key,
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="stale", refresh_token="refresh-me"),
        expires_at=_future(hours=-1),
    )
    with db_conn.read() as view:
        assert view.get(GRANTS, (scope_key, "google-calendar"))["tenant_id"] is None

    async def _refreshed(self, form: dict) -> NormalizedToken:
        return NormalizedToken(
            access_token="fresh-token", refresh_token=None, token_type="Bearer", expires_in=3600, scopes=["s"]
        )

    monkeypatch.setattr(OAuth2Resolver, "_request_token", _refreshed)
    await connection_credential(_catalog_without_tools(db_conn), "google-calendar", _user_context(conn_user))

    with db_conn.read() as view:
        assert view.get(GRANTS, (scope_key, "google-calendar"))["tenant_id"] == "t"


# --- scope drift after consent --------------------------------------------------------------------
#
# `handle_callback` validates the consent screen, but a grant stops covering the declared scopes in
# two ways that never pass through it. Both end where the consent guard's own docstring says it must
# not: a panel reporting connected over tools that 403 with nothing explaining why.


async def test_a_grant_missing_a_newly_declared_scope_reads_as_disconnected(db_conn, conn_user, google_creds):
    """The app widened its declared scopes in a redeploy. Every existing grant is now short, and
    nothing will ever re-prompt for it — the token still works, for less than the tools need."""
    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=_scope_of(conn_user),
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="live-token", scopes=["s"]),
        expires_at=_future(hours=1),
    )
    catalog = _catalog_without_tools(db_conn, resolver=_resolver(["s", "newly-declared"]))

    assert await connection_credential(catalog, "google-calendar", _user_context(conn_user)) is None


def _oauth2_records(caplog, level: int) -> list:
    """Only this module's records: `caplog` captures every logger, and the store's own
    "no encryption key" warning would otherwise be counted as one of ours."""
    return [r for r in caplog.records if r.name == "rb2.connections.oauth2" and r.levelno == level]


async def _seed_short_grant(db_conn, scope_key: str, scopes: list[str]) -> None:
    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=_scope_of(scope_key),
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="live-token", scopes=scopes),
        expires_at=_future(hours=1),
    )


async def test_a_scope_shortfall_is_warned_about_once_not_on_every_poll(db_conn, conn_user, google_creds, caplog):
    """`resolve` is on the polling path — the panel asks every few seconds and every turn asks again.

    Logged unconditionally, this was ~7 WARNINGs a minute for ONE affected user, forever, until they
    reconnected; mid-migration that is every user at once and it buries every real warning. Found by
    running a real app, not by a test, because every test here asserts the return value and none asserted
    the log volume.
    """
    await _seed_short_grant(db_conn, conn_user, ["s"])
    catalog = _catalog_without_tools(db_conn, resolver=_resolver(["s", "newly-declared"]))

    with caplog.at_level(logging.DEBUG, logger="rb2.connections.oauth2"):
        results = [await connection_credential(catalog, "google-calendar", _user_context(conn_user)) for _ in range(3)]

    assert results == [None, None, None]  # behaviour is unchanged — only the log volume is
    warnings = _oauth2_records(caplog, logging.WARNING)
    assert len(warnings) == 1, f"expected one WARNING for three polls, got {len(warnings)}"
    assert "newly-declared" in warnings[0].getMessage()
    # the per-user detail is demoted, not lost — every call still leaves a DEBUG carrying the scope
    debugs = [r for r in _oauth2_records(caplog, logging.DEBUG) if conn_user in r.getMessage()]
    assert len(debugs) == 3


async def test_a_second_user_hitting_the_same_shortfall_is_not_warned_about_again(
    db_conn, conn_user, google_creds, caplog
):
    """The whole point: the actionable fact is about the app's configuration, and it reads the same
    for the first user and the ten-thousandth. Keying the flag on the user instead would both repeat
    the warning per user and grow the set with nothing bounding it."""
    other_user = f"{conn_user}-second"
    await _seed_short_grant(db_conn, conn_user, ["s"])
    await _seed_short_grant(db_conn, other_user, ["s"])
    catalog = _catalog_without_tools(db_conn, resolver=_resolver(["s", "newly-declared"]))

    with caplog.at_level(logging.DEBUG, logger="rb2.connections.oauth2"):
        await connection_credential(catalog, "google-calendar", _user_context(conn_user))
        await connection_credential(catalog, "google-calendar", _user_context(other_user))

    assert len(_oauth2_records(caplog, logging.WARNING)) == 1
    # ...and both users are still individually visible at DEBUG
    assert any(conn_user in r.getMessage() for r in _oauth2_records(caplog, logging.DEBUG))
    assert any(other_user in r.getMessage() for r in _oauth2_records(caplog, logging.DEBUG))


async def test_a_different_missing_scope_set_is_still_warned_about(db_conn, conn_user, google_creds, caplog):
    """The flag must silence repetition, never a genuinely new problem: a second connection drifting
    on a different scope is a different fact about the configuration and has to be said."""
    await _seed_short_grant(db_conn, conn_user, ["s"])
    resolver = _resolver(["s", "first-scope"])
    with caplog.at_level(logging.WARNING, logger="rb2.connections.oauth2"):
        await connection_credential(
            _catalog_without_tools(db_conn, resolver=resolver), "google-calendar", _user_context(conn_user)
        )
        # the same resolver, now declaring something else as well — a new shortfall, not a repeat
        resolver._scopes = ["s", "first-scope", "second-scope"]
        await connection_credential(
            _catalog_without_tools(db_conn, resolver=resolver), "google-calendar", _user_context(conn_user)
        )

    warnings = [r.getMessage() for r in _oauth2_records(caplog, logging.WARNING)]
    assert len(warnings) == 2
    assert "second-scope" in warnings[1]


async def test_a_grant_whose_scopes_are_not_a_list_still_resolves(db_conn, conn_user, google_creds):
    """`credential_data` is whatever JSON the row holds, and a bare `str` iterates as *characters* —
    so a scalar `"s"` would subtract letters from the declared set and report everything missing,
    disconnecting every user at once. Anything that is not a list of strings is unreported."""
    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=_scope_of(conn_user),
        connection_id="google-calendar",
        credential_data={"access_token": "live-token", "refresh_token": "r", "scopes": "s"},
        expires_at=_future(hours=1),
    )

    token = await connection_credential(_catalog_without_tools(db_conn), "google-calendar", _user_context(conn_user))

    assert token == "live-token"


async def test_a_grant_covering_more_than_is_declared_still_resolves(db_conn, conn_user, google_creds):
    """A superset is accepted, not drift: a provider may report more than was asked for."""
    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=_scope_of(conn_user),
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="live-token", scopes=["s", "extra"]),
        expires_at=_future(hours=1),
    )

    token = await connection_credential(_catalog_without_tools(db_conn), "google-calendar", _user_context(conn_user))

    assert token == "live-token"


async def test_a_grant_that_recorded_no_scopes_still_resolves(db_conn, conn_user, google_creds):
    """Rows predate this package storing scopes, and providers exist that never echo them. Reading
    "no scope list" as "granted nothing" would disconnect every one of them — far worse than the
    drift being guarded, so an absent list means nothing is missing."""
    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=_scope_of(conn_user),
        connection_id="google-calendar",
        credential_data={"access_token": "live-token", "refresh_token": "r", "token_type": "Bearer"},
        expires_at=_future(hours=1),
    )

    token = await connection_credential(_catalog_without_tools(db_conn), "google-calendar", _user_context(conn_user))

    assert token == "live-token"


async def test_a_refresh_that_comes_back_narrowed_reads_as_disconnected(db_conn, conn_user, google_creds, monkeypatch):
    """Access narrowed at the provider after consent: the refresh still succeeds, for less. The
    stored grant is left as it was, so the next attempt reaches the same answer rather than a
    half-written one, and the user's route back is Connect."""
    store = ConnectionGrantStore(db_conn)
    await store.upsert_grant(
        scope_key=_scope_of(conn_user),
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="stale", refresh_token="refresh-me", scopes=["s"]),
        expires_at=_future(hours=-1),
    )

    async def _narrowed(self, form: dict) -> NormalizedToken:
        return NormalizedToken(
            access_token="fresh-token",
            refresh_token=None,
            token_type="Bearer",
            expires_in=3600,
            scopes=["something-else"],
        )

    monkeypatch.setattr(OAuth2Resolver, "_request_token", _narrowed)

    assert (
        await connection_credential(_catalog_without_tools(db_conn), "google-calendar", _user_context(conn_user))
        is None
    )
    grant = await store.get_grant(_scope_of(conn_user), "google-calendar")
    assert grant is not None
    assert grant.credential_data["access_token"] == "stale"  # untouched


async def test_a_refresh_records_the_scopes_the_provider_reported(db_conn, conn_user, google_creds, monkeypatch):
    """The provider's answer is the newer one about the same grant, so it replaces the stored list
    rather than perpetuating it — otherwise the record drifts from reality with every refresh."""
    store = ConnectionGrantStore(db_conn)
    await store.upsert_grant(
        scope_key=_scope_of(conn_user),
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="stale", refresh_token="refresh-me", scopes=["s"]),
        expires_at=_future(hours=-1),
    )

    async def _widened(self, form: dict) -> NormalizedToken:
        return NormalizedToken(
            access_token="fresh-token", refresh_token=None, token_type="Bearer", expires_in=3600, scopes=["s", "extra"]
        )

    monkeypatch.setattr(OAuth2Resolver, "_request_token", _widened)

    assert await connection_credential(_catalog_without_tools(db_conn), "google-calendar", _user_context(conn_user))
    grant = await store.get_grant(_scope_of(conn_user), "google-calendar")
    assert grant is not None
    assert grant.credential_data["scopes"] == ["s", "extra"]


@pytest.mark.parametrize(
    ("connection_id", "with_identity"),
    [
        ("never-declared", True),  # not in the catalog at all
        ("google-calendar", False),  # no identity -> not a scope, so never a lookup key
    ],
)
async def test_connection_credential_degrades_to_none(db_conn, conn_user, connection_id, with_identity):
    context = _user_context(conn_user) if with_identity else None

    assert await connection_credential(_catalog_without_tools(db_conn), connection_id, context) is None


async def test_connection_credential_is_none_when_not_connected(db_conn, conn_user, google_creds):
    """Declared, identified, but never granted — "not connected right now", not an error."""
    assert (
        await connection_credential(_catalog_without_tools(db_conn), "google-calendar", _user_context(conn_user))
        is None
    )


async def test_connection_credential_never_raises_a_resolver_bug(db_conn, conn_user, google_creds, monkeypatch):
    """A third-party resolver's failure must degrade the one connection, not the caller's request."""
    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=_scope_of(conn_user),
        connection_id="google-calendar",
        credential_data=_credential_data(),
        expires_at=_future(hours=1),
    )

    def _boom(self, **kwargs):
        raise RuntimeError("resolver exploded")

    monkeypatch.setattr(OAuth2Resolver, "scope_key_for", _boom)

    assert (
        await connection_credential(_catalog_without_tools(db_conn), "google-calendar", _user_context(conn_user))
        is None
    )


async def test_connection_credential_survives_a_catalog_with_no_database(conn_user, google_creds):
    """`database()` raises until the app lifespan captures it. This seam promises it never raises —
    an app's own client calls it mid-request, where an exception takes out an unrelated turn."""
    catalog = connections_catalog()
    catalog.add("google-calendar", display_name="Google Calendar", resolver=_resolver(), credential_only=True)

    assert await connection_credential(catalog, "google-calendar", _user_context(conn_user)) is None


# --- the "connecting this unlocks nothing" boot guard -----------------------------
#
# Declaring a connection with nothing to consume it is legal but almost never intended: the user
# completes a real consent screen, the panel says "connected", and the agent gains nothing. Every
# visible signal reports success, which is what made it survive so long unnoticed.


def _configure_one(*, with_tools: bool = False, credential_only: bool = False) -> None:
    """Declare one connection and run the boot-time `configure` an app gets from `RagbitsApp.fastapi()`."""
    ext = connections_catalog()
    ext.add("google-calendar", display_name="Google Calendar", resolver=_resolver(), credential_only=credential_only)
    if with_tools:
        ext.tools("google-calendar")(_FakeCalendarTools)
    ext.configure(object())


def test_a_connection_nothing_consumes_warns_at_boot(caplog, google_creds):
    with caplog.at_level(logging.WARNING, logger="rb2.connections"):
        _configure_one()

    assert "google-calendar" in caplog.text
    assert "unlock nothing" in caplog.text


def test_a_credential_only_connection_is_silent(caplog, google_creds):
    """The app said it reads the credential itself — that is a consumer, just not one we can see."""
    with caplog.at_level(logging.WARNING, logger="rb2.connections"):
        _configure_one(credential_only=True)

    assert "unlock nothing" not in caplog.text


def test_a_connection_with_tools_is_silent(caplog, google_creds):
    with caplog.at_level(logging.WARNING, logger="rb2.connections"):
        _configure_one(with_tools=True)

    assert "unlock nothing" not in caplog.text


def test_tools_for_an_undeclared_connection_is_still_a_boot_error(google_creds):
    """The guard must not weaken the existing check in the opposite direction."""
    ext = connections_catalog()
    ext.tools("never-declared")(_FakeCalendarTools)

    with pytest.raises(ValueError, match="undeclared connection"):
        ext.configure(object())


# --- a tool that raises is a tool failure, not a turn failure --------------------------------------
#
# Only two of the four SDKs convert a tool exception into a tool result on their own: OpenAI's does,
# Claude's edge hand-rolls it, and Pydantic AI + ragbits do neither. So the boundary lives in core,
# at the one place a handler is bound — an edge cannot forget what it never had to remember.


class _ExplodingTools:
    def __init__(self, access_token: str) -> None:
        self.token = access_token

    async def do_thing(self, x: str) -> str:
        """A tool that fails the way a real one does."""
        raise RuntimeError("401 Unauthorized for https://api.example.test/v1?key=SUPER-SECRET")

    async def be_cancelled(self, x: str) -> str:
        """A tool interrupted by the client going away."""
        raise asyncio.CancelledError


async def _one_tool(db_conn, conn_user, cls, method: str):
    conns = connections_catalog()
    conns._db = db_conn
    conns.add("google-calendar", display_name="Cal", resolver=_resolver())
    conns.tools("google-calendar")(cls)
    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=_scope_of(conn_user),
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="live-token"),
        expires_at=_future(hours=1),
    )
    resolved = await resolve_connected_tools(conns, _user_context(conn_user))
    return next(spec for spec in resolved[0].specs if spec.method_name == method)


async def test_a_tool_that_raises_returns_a_tool_error(db_conn, conn_user, google_creds):
    spec = await _one_tool(db_conn, conn_user, _ExplodingTools, "do_thing")

    result = await spec.handler(x="hi")

    # the model is told the tool failed, and the turn is not torn down
    assert "google-calendar__do_thing" in result
    assert "RuntimeError" in result
    # ...but never the exception's text: an httpx message carries the URL, query string and keys
    assert "SUPER-SECRET" not in result
    assert "api.example.test" not in result


async def test_a_cancelled_tool_still_cancels_the_turn(db_conn, conn_user, google_creds):
    """`CancelledError` is a BaseException, so the guard must not swallow a client disconnect."""
    spec = await _one_tool(db_conn, conn_user, _ExplodingTools, "be_cancelled")

    with pytest.raises(asyncio.CancelledError):
        await spec.handler(x="hi")


async def test_the_guard_preserves_what_the_sdks_infer_schemas_from(db_conn, conn_user, google_creds):
    """The Pydantic AI and OpenAI edges build each tool's schema from the handler *object* — they
    never read `ToolSpec.parameters`. A wrapper that lost the signature would publish a tool with no
    arguments on both, silently. This is the one way this change could break them."""
    spec = await _one_tool(db_conn, conn_user, _FakeCalendarTools, "do_thing")
    raw = _FakeCalendarTools("live-token").do_thing

    assert spec.handler.__name__ == raw.__name__
    assert spec.handler.__doc__ == raw.__doc__
    # `__wrapped__` is what carries this: `signature` follows it to the original method, which is
    # also why a tool class using PEP 563 resolves its hints against ITS module's globals, not
    # core's. Sever the link and both edges fall back to the wrapper's own `(*args, **kwargs)`.
    assert inspect.signature(spec.handler) == inspect.signature(raw)
    # Unwrapped all the way down, because `bind` stacks two wrappers now: the credential screen
    # (ADR 0057) inside the guard. What matters is that the chain stays unbroken to the original
    # method — a single severed `__wrapped__` anywhere in it costs both edges their schema.
    # Compared through `__func__`: `raw` is bound to a different instance than the spec's handler
    # is, so neither `is` nor `==` holds on the bound methods themselves.
    assert inspect.unwrap(spec.handler).__func__ is _FakeCalendarTools.do_thing
    # every PARAMETER hint survives — that is what the two edges build their schema from
    params = {name: hint for name, hint in get_type_hints(raw).items() if name != "return"}
    assert {name: hint for name, hint in get_type_hints(spec.handler).items() if name != "return"} == params
    # and core's own schema, which the Claude edge reads verbatim, is untouched
    assert spec.parameters == describe_tools(_FakeCalendarTools, "google-calendar")[0].parameters


async def test_a_guarded_tool_answers_a_failure_with_a_string(db_conn, conn_user, google_creds):
    """A tool declaring `list[dict]` still answers a failure with a string.

    The guard does NOT try to hide the declared return type to match: `inspect.signature` follows
    `__wrapped__` and reports it regardless, so the only honest statement is that no edge reads a
    return type to build an input schema. Pinned here so a future attempt to "fix" the mismatch by
    dropping `__wrapped__` fails the test above instead of quietly costing both edges their schemas.
    """
    spec = await _one_tool(db_conn, conn_user, _ExplodingTools, "do_thing")

    assert isinstance(await spec.handler(x="hi"), str)
    assert inspect.signature(spec.handler).return_annotation is not inspect.Signature.empty


# --- one tenant cannot read another's grant ---------------------------------------------------------
#
# `EmbedTokenRequest.user_id` is whatever the host app sends — it constrains nothing — so two tenants
# embedding the widget can each mint `user_id="alice"`. Keyed on the bare user id, the second
# tenant's alice read, refreshed and could delete the first tenant's Google access token. The tenant
# has to be part of the key itself; a check anywhere else leaves the key ambiguous, and the key is
# what the store looks rows up by.


async def test_two_tenants_sharing_a_user_id_do_not_share_a_grant(db_conn, google_creds):
    """The collision the key format exists to prevent, driven through the public entry point."""
    shared_user = f"alice_{uuid.uuid4().hex[:8]}"
    catalog = _catalog_without_tools(db_conn)
    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=_scope_of(shared_user, "tenant-a"),
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="tenant-a-secret"),
        expires_at=_future(hours=1),
    )

    a = UserContext(tenant_id="tenant-a", conversation_id="c", user_id=shared_user)
    b = UserContext(tenant_id="tenant-b", conversation_id="c", user_id=shared_user)

    assert await connection_credential(catalog, "google-calendar", a) == "tenant-a-secret"
    assert await connection_credential(catalog, "google-calendar", b) is None  # the whole point


def test_a_user_scoped_key_is_qualified_by_the_tenant():
    """Unit-level, so the property is pinned even if no caller happens to exercise it."""
    resolver = _resolver()

    assert resolver.scope_key_for(user_id="alice", tenant_id="tenant-a") != resolver.scope_key_for(
        user_id="alice", tenant_id="tenant-b"
    )
    assert resolver.scope_key_for(user_id="alice", tenant_id="t") == resolver.scope_key_for(
        user_id="alice", tenant_id="t"
    )
    # Neither half can be crafted to forge the other's key. The host supplies BOTH on the embed
    # path, so a plain separator would be forgeable — ("a|b", "alice") and ("a", "b|alice") collapse
    # to one string. Length-prefixing the tenant keeps the split unambiguous for any content.
    for separator in ("\x00", ":", "|", "/"):
        assert resolver.scope_key_for(user_id="alice", tenant_id=f"a{separator}b") != resolver.scope_key_for(
            user_id=f"b{separator}alice", tenant_id="a"
        )
    # half an identity is not an identity — both callers already treat "" as "not connected"
    assert resolver.scope_key_for(user_id="", tenant_id="t") == ""
    assert resolver.scope_key_for(user_id="alice", tenant_id="") == ""


def test_a_tenant_scoped_connection_is_unchanged_by_the_qualification():
    """A tenant-scoped grant is already shared by everyone in the tenant — the user id must stay out
    of its key, or every member would get their own copy of what is meant to be one credential."""
    resolver = _resolver(scope_kind="tenant")

    assert resolver.scope_key_for(user_id="alice", tenant_id="acme") == "acme"
    assert resolver.scope_key_for(user_id="bob", tenant_id="acme") == "acme"


async def test_the_v2_upgrade_drops_grants_it_cannot_attribute_to_a_tenant(db_conn, caplog):
    """v1 keyed a per-user grant on the bare user id, and the row records no tenant — so there is no
    correct re-key, only a guess. They are deleted rather than orphaned: left in place they are
    unreachable *and* still hold live credential material nothing can revoke."""
    from rb2.connections.store import _upgrade

    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key="legacy-bare-user-id",
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="orphaned"),
        expires_at=_future(hours=1),
    )

    with caplog.at_level(logging.WARNING, logger="rb2.connections.store"):
        with db_conn.write_sync() as view:
            _upgrade(view, 1)

    assert _grant_rows_for(db_conn, "legacy-bare-user-id") == []
    assert "reconnect" in caplog.text


# --- an unidentified caller has no scope -----------------------------------------------------------
#
# `Principal.user_id` is not guaranteed non-empty: `EmbedTokenRequest` sets no minimum length, so a
# host embedding the widget for anonymous visitors can mint user_id="" for every one of them (and
# tenant_key falls back to user_id, so a tenant-scoped resolver is no safer). Every such visitor
# would share ONE grant row — whoever completed a real consent screen would have their access read,
# and deleted, by everyone else.


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/api/connections"),
        ("get", "/api/connections/google-calendar/authorize"),
        ("delete", "/api/connections/google-calendar"),
    ],
)
def test_an_unidentified_caller_is_refused_by_every_connections_route(conn_client, method, path):
    response = getattr(conn_client, method)(path, headers=_bearer(""))

    assert response.status_code == 401
    assert "launcher" in response.json()["detail"].lower()


def test_an_unidentified_caller_cannot_read_another_users_grant(conn_client, db_conn, conn_user):
    """The concrete leak: a real grant exists, and the anonymous visitor must not see it as theirs."""
    _seed_grant(db_conn, conn_user)

    assert conn_client.get("/api/connections", headers=_bearer(conn_user)).json()["connections"][0]["connected"] is True
    assert conn_client.get("/api/connections", headers=_bearer("")).status_code == 401


async def test_both_halves_refuse_an_unidentified_caller(conn_client, db_conn, conn_user, google_creds):
    """The router and the turn path must agree, and are asserted together on purpose.

    They already disagreed once: `tools._credential_for` refused an empty scope from the beginning
    while the router happily used it as a lookup key, so the panel reported another visitor's
    connection as yours while the tools stayed locked — which reads as the *old* "connecting unlocks
    nothing" bug rather than as a leak, and would have survived a long time.

    Pinning both in one test, rather than extracting a shared guard, is deliberate: the three call
    sites want three different outcomes (401 here, None on a turn, ValueError in the store), so what
    could be shared is a one-line predicate. What was missing was never an abstraction — it was a
    test that names the two paths in the same breath.
    """
    # Seeded with `await` rather than `_seed_grant`, which wraps asyncio.run() for the sync tests.
    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=_scope_of(conn_user),
        connection_id="google-calendar",
        credential_data=_credential_data(),
        expires_at=_future(hours=1),
    )
    catalog = _catalog_without_tools(db_conn)
    spec = catalog.connections()["google-calendar"]

    # the request path refuses...
    assert conn_client.get("/api/connections", headers=_bearer("")).status_code == 401
    # ...and so does the turn path, for the same identity
    credential = await _credential_for(
        spec,
        connection_id="google-calendar",
        user_context=_user_context(""),
        store=ConnectionGrantStore(db_conn),
    )
    assert credential is None


# --- an app whose connections are optional ---------------------------------------------------------
#
# An app declares its connections only when their provider is configured, and holds `None` otherwise
# (`if GOOGLE_CONFIGURED: conns = connections()`). Every agent still calls the builder on every turn,
# so `None` has to mean "no tools", not a crash mid-turn — and all four adapter edges funnel here, so
# raising made the absence of an OPTIONAL capability break the whole turn on every SDK at once.


async def test_no_catalog_at_all_resolves_to_no_tools(conn_user):
    assert await resolve_connected_tools(None, _user_context(conn_user)) == []


async def test_no_catalog_reads_no_credential_either(conn_user):
    """The sibling already answered None here; the two take the same argument and must agree."""
    assert await connection_credential(None, "google-calendar", _user_context(conn_user)) is None


async def test_every_adapter_edge_survives_an_app_with_no_connections(conn_user):
    """The reason this belongs in core rather than in each example: one missing guard reached all
    four SDK edges, because every one of them funnels through `resolve_connected_tools`."""
    from rb2.adapters.claude import build_tools as claude_tools
    from rb2.adapters.openai import build_tools as openai_tools
    from rb2.adapters.pydantic import build_tools as pydantic_tools
    from rb2.adapters.ragbits import build_tools as ragbits_tools

    user = _user_context(conn_user)
    assert await _under_capability(None, user, pydantic_tools) == []
    assert await _under_capability(None, user, openai_tools) == []
    assert await _under_capability(None, user, ragbits_tools) == []
    assert await _under_capability(None, user, claude_tools) == (None, [])  # Claude's edge answers (server, allowed)


@pytest.fixture(autouse=True)
def launcher_application_identity(application_launcher):
    return application_launcher


# --- a revocation overtakes a consent in flight (ADR 0202) -----------------------------------------


def test_a_consent_begun_before_a_disconnect_is_not_kept_after_it(conn_client, conn_user, db_conn):
    """The Connect popup was opened, then the person disconnected (another tab, an operator), then the
    provider redirected back: the old consent must not bring the connection back."""
    _seed_grant(db_conn, conn_user)
    with respx.mock(assert_all_called=False) as respx_mock:
        respx_mock.post("https://oauth2.googleapis.com/token").mock(
            return_value=httpx.Response(
                200,
                json={
                    "access_token": "late-access-token",
                    "refresh_token": "late-refresh-token",
                    "expires_in": 3600,
                    "scope": _CONN_CLIENT_SCOPE,
                    "token_type": "Bearer",
                },
            )
        )
        state = conn_client.get(
            "/api/connections/google-calendar/authorize",
            params={"return_to": "http://localhost:5173/"},
            headers=_bearer(conn_user),
        ).json()["state"]
        disconnected = conn_client.delete("/api/connections/google-calendar", headers=_bearer(conn_user))
        assert disconnected.json() == {"success": True}
        callback = conn_client.get(f"/api/connections/callback?code=fake-code&state={state}")
    assert "window.close()" not in callback.text  # a failure the person reads
    store = ConnectionGrantStore(db_conn)
    assert asyncio.run(store.get_grant(_scope_of(conn_user, conn_user), "google-calendar")) is None
    listed = conn_client.get("/api/connections", headers=_bearer(conn_user)).json()["connections"]
    assert listed[0]["connected"] is False


async def test_a_state_whose_generation_moved_while_its_url_was_built_is_not_minted(db_conn, conn_user):
    reader = ConnectionGrantStore(db_conn, tenant_id="t")
    fence = {(conn_user, "google-calendar"): await reader.generation(conn_user, "google-calendar")}
    await reader.delete_grant(conn_user, "google-calendar")  # a Disconnect lands mid-authorize
    with pytest.raises(GrantRevoked):
        await ConnectionGrantStore(db_conn, tenant_id="t", fence=fence).save_oauth_state(
            "s-" + uuid.uuid4().hex, scope_key=conn_user, connection_id="google-calendar", return_to=None
        )
