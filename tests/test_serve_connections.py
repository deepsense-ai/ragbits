"""Connections: the grant store, the ``/api/connections`` routes (dispatched through the
``CredentialResolver``/``Connectable`` protocols), and per-turn toolset assembly.

Runs against the shared embedded ``db_conn`` database. Connection tables (``connections/grants``/
``connections/oauth_states``) are not tenant-scoped, so each test uses a unique ``scope_key`` —
isolation by key uniqueness, no cleanup needed (the db file dies with the session).
"""

from __future__ import annotations

import asyncio
import types
import uuid
from datetime import datetime, timedelta, timezone
from typing import Literal

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from rb2.serve.app import build_fastapi_app
from rb2.serve.registration import UserContext
from rb2.connections import connections
from rb2.connections import (
    GOOGLE,
    ConnectionGrantStore,
    ConnectionSpec,
    NormalizedToken,
    OAuth2ProviderConfig,
    OAuth2Resolver,
    StaticApiKeyResolver,
)
from rb2.core.principal import Principal
from rb2.connections.store import GRANTS, OAUTH_STATES

_EMBED_SECRET = "test-connections-secret"


def _catalog_extension(catalog):
    """The connections extension carrying an already-built spec dict — how a test app declares
    its connections since the extraction (@nb/task/0058)."""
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


async def test_oauth_state_consumed_exactly_once(db_conn, conn_user):
    store = ConnectionGrantStore(db_conn)
    state = f"state-{uuid.uuid4().hex}"
    await store.save_oauth_state(
        state, scope_key=conn_user, connection_id="google-calendar", return_to="http://localhost:5173/"
    )
    assert await store.consume_oauth_state(state) == (conn_user, "google-calendar", "http://localhost:5173/")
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
    await store.save_oauth_state("stale-on-boot", scope_key=conn_user, connection_id="c", return_to=None)
    _backdate_oauth_state(db_conn, "stale-on-boot")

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
                swept = view.get(OAUTH_STATES, ("stale-on-boot",)) is None
            if swept:
                break
        assert swept, "the cleanup loop did not sweep on startup — it is still sleeping first"
    finally:
        await lifespan.__aexit__(None, None, None)


async def test_sweep_prunes_expired_oauth_states_but_never_grants(db_conn, conn_user):
    """Every abandoned authorize flow leaves a `connections/oauth_states` row behind, and the
    TTL only makes it unreadable — the periodic sweep is the only thing that deletes it, or the
    table grows without bound on a long-running server.

    Grants are the deliberate exception: there `expires_at` means "refresh before use", not "row is
    garbage", so an expired grant must survive the sweep (it still holds the refresh token).
    """
    from rb2.connections import sweep_expired_states

    store = ConnectionGrantStore(db_conn)
    await store.save_oauth_state("stale-state", scope_key=conn_user, connection_id="c", return_to=None)
    await store.save_oauth_state("live-state", scope_key=conn_user, connection_id="c", return_to=None)
    _backdate_oauth_state(db_conn, "stale-state")
    await store.upsert_grant(
        scope_key=conn_user,
        connection_id="google-calendar",
        credential_data=_credential_data(refresh_token="still-usable"),
        expires_at=_future(hours=-1),  # expired access token — the grant is still the refresh token's home
    )

    await sweep_expired_states(db_conn)

    with db_conn.read() as view:
        remaining = {key[0] for key, row in view.prefix(OAUTH_STATES) if row["scope_key"] == conn_user}
    assert remaining == {"live-state"}  # the expired one is gone, the live one untouched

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
            resolver=_resolver(["https://www.googleapis.com/auth/calendar.events"]),
        )
    }
    app = build_fastapi_app(adapters={}, db=db_conn, extensions={"connections": _catalog_extension(catalog)})
    with TestClient(app) as client:
        yield client


def _bearer(user_id: str) -> dict[str, str]:
    token = mint_embed_token(user_id=user_id, tenant_key=user_id, secret=_EMBED_SECRET)
    return {"Authorization": f"Bearer {token}"}


def test_list_connections_requires_auth(conn_client):
    assert conn_client.get("/api/connections").status_code == 401


def _seed_grant(
    db_conn,
    user_id: str,
    connection_id: str = "google-calendar",
    *,
    refresh_token: str = "r",
    expires_in_hours: int = 1,
) -> None:
    async def _run():
        await ConnectionGrantStore(db_conn).upsert_grant(
            scope_key=user_id,
            connection_id=connection_id,
            credential_data=_credential_data(access_token="t", refresh_token=refresh_token),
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
        }
    ]

    _seed_grant(db_conn, conn_user)
    connected = conn_client.get("/api/connections", headers=_bearer(conn_user)).json()["connections"]
    assert connected[0]["connected"] is True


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
        row = txn.get(GRANTS, (conn_user, "google-calendar"))
        assert row is not None
        row["credential_data"] = "enc:not-a-valid-fernet-token"
        txn.put(GRANTS, (conn_user, "google-calendar"), row)
    resp = conn_client.get("/api/connections", headers=_bearer(conn_user))
    assert resp.status_code == 200
    assert resp.json()["connections"][0]["connected"] is False


def test_authorize_forces_consent_only_without_refresh_token(conn_client, db_conn, conn_user):
    first = conn_client.get("/api/connections/google-calendar/authorize", headers=_bearer(conn_user))
    assert first.status_code == 200
    url = first.json()["authorize_url"]
    assert "access_type=offline" in url
    assert "include_granted_scopes=true" in url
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
    app = build_fastapi_app(adapters={}, db=db_conn, extensions={"connections": _catalog_extension(catalog)})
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

    grant = asyncio.run(ConnectionGrantStore(db_conn).get_grant(conn_user, "google-calendar"))
    assert grant is not None
    assert grant.credential_data["access_token"] == "granted-access-token"
    assert grant.credential_data["refresh_token"] == "granted-refresh-token"

    listed = conn_client.get("/api/connections", headers=_bearer(conn_user)).json()["connections"]
    assert listed[0]["connected"] is True


def test_callback_access_denied_writes_no_grant(conn_client, db_conn, conn_user):
    authorize = conn_client.get(
        "/api/connections/google-calendar/authorize",
        params={"return_to": "http://localhost:5173/"},
        headers=_bearer(conn_user),
    )
    state = authorize.json()["state"]

    callback = conn_client.get(f"/api/connections/callback?error=access_denied&state={state}")
    assert callback.status_code == 200  # renders the close page, never a 5xx

    assert _grant_rows_for(db_conn, conn_user) == []


def test_callback_invalid_state_explains_itself_without_writing_a_grant(conn_client, db_conn, conn_user):
    """A state that was never minted, already used, or has aged past its 10-minute TTL (a slow consent
    screen is enough) must not vanish silently: the popup stays open and says it can be retried, rather
    than closing itself and leaving the panel to report "not connected" with no explanation."""
    callback = conn_client.get("/api/connections/callback?code=x&state=never-minted")
    assert callback.status_code == 200
    assert "window.close()" not in callback.text  # a failure does NOT auto-close
    assert "expired or was already used" in callback.text
    assert _grant_rows_for(db_conn, conn_user) == []


def test_disconnect_removes_grant(conn_client, db_conn, conn_user):
    _seed_grant(db_conn, conn_user)
    resp = conn_client.request("DELETE", "/api/connections/google-calendar", headers=_bearer(conn_user))
    assert resp.status_code == 200
    assert resp.json() == {"success": True}
    after = conn_client.get("/api/connections", headers=_bearer(conn_user)).json()["connections"]
    assert after[0]["connected"] is False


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
    app = build_fastapi_app(adapters={}, db=db_conn, extensions={"connections": _catalog_extension(catalog)})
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
    app = build_fastapi_app(adapters={}, db=db_conn, extensions={"connections": _catalog_extension(catalog)})
    with TestClient(app) as client:
        resp = client.request("DELETE", "/api/connections/static-tool", headers=_bearer(conn_user))
    assert resp.status_code == 404


# --- the Pydantic edge (per-turn tool assembly) ----------------------------------------


class _FakeCalendarTools:
    def __init__(self, access_token: str) -> None:
        self.token = access_token

    async def do_thing(self, x: str) -> str:
        """A tool."""
        return x

    async def _private(self) -> None:  # must not become a tool
        ...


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
    from rb2.adapters.pydantic import build_connection_tools

    assert await build_connection_tools(_app_with_fake_tools(db_conn), _user_context(conn_user)) == []
    assert await build_connection_tools(_app_with_fake_tools(db_conn), None) == []


async def test_pydantic_exposes_public_async_methods(db_conn, conn_user, google_creds):
    from rb2.adapters.pydantic import build_connection_tools

    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=conn_user,
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="live-token"),
        expires_at=_future(hours=1),
    )
    toolsets = await build_connection_tools(_app_with_fake_tools(db_conn), _user_context(conn_user))
    assert len(toolsets) == 1
    # Qualified by its connection, in core — so the same name is what every SDK shows the model.
    assert set(toolsets[0].tools) == {"google-calendar__do_thing"}  # self + _private excluded


async def test_pydantic_refreshes_expired_token(db_conn, conn_user, google_creds):
    from rb2.adapters.pydantic import build_connection_tools

    store = ConnectionGrantStore(db_conn)
    await store.upsert_grant(
        scope_key=conn_user,
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="stale-token", refresh_token="refresh-1"),
        expires_at=_future(hours=-1),  # expired -> must refresh
    )
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.post("https://oauth2.googleapis.com/token").mock(
            return_value=httpx.Response(200, json={"access_token": "fresh-token", "expires_in": 3600})
        )
        toolsets = await build_connection_tools(_app_with_fake_tools(db_conn), _user_context(conn_user))
    assert len(toolsets) == 1
    refreshed = await store.get_grant(conn_user, "google-calendar")
    assert refreshed is not None
    assert refreshed.credential_data["access_token"] == "fresh-token"
    assert refreshed.credential_data["refresh_token"] == "refresh-1"  # preserved
    assert refreshed.is_expired is False


async def test_pydantic_skips_when_refresh_fails(db_conn, conn_user, google_creds):
    from rb2.adapters.pydantic import build_connection_tools

    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=conn_user,
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="stale-token", refresh_token="revoked-refresh"),
        expires_at=_future(hours=-1),
    )
    with respx.mock(assert_all_called=True) as respx_mock:
        respx_mock.post("https://oauth2.googleapis.com/token").mock(
            return_value=httpx.Response(400, json={"error": "invalid_grant"})
        )
        toolsets = await build_connection_tools(_app_with_fake_tools(db_conn), _user_context(conn_user))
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
    from rb2.adapters.pydantic import build_connection_tools

    store = ConnectionGrantStore(db_conn)
    for connection_id in ("broken", "working"):
        await store.upsert_grant(
            scope_key=conn_user,
            connection_id=connection_id,
            credential_data=_credential_data(),
            expires_at=_future(hours=1),
        )
    toolsets = await build_connection_tools(_app_with_broken_and_working_tools(db_conn), _user_context(conn_user))
    assert len(toolsets) == 1
    assert set(toolsets[0].tools) == {"working__do_working_thing"}


async def test_pydantic_static_api_key_tool(monkeypatch, db_conn, conn_user):
    """The non-interactive path end to end: no grant row anywhere, just a configured env var."""
    from rb2.adapters.pydantic import build_connection_tools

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

    toolsets = await build_connection_tools(conns, _user_context(conn_user))
    assert len(toolsets) == 1
    assert set(toolsets[0].tools) == {"maps__geocode"}


# --- the OpenAI edge (, same core resolution, different render) ----------------


async def test_openai_empty_without_grant(db_conn, conn_user, google_creds):
    from rb2.adapters.openai import build_connection_tools

    assert await build_connection_tools(_app_with_fake_tools(db_conn), _user_context(conn_user)) == []
    assert await build_connection_tools(_app_with_fake_tools(db_conn), None) == []


async def test_openai_wraps_methods_as_function_tools(db_conn, conn_user, google_creds):
    """The OpenAI edge turns each connected tool method into an ``agents`` FunctionTool that attaches
    to an Agent — the executable check that a connection reaches an OpenAI run, not just Pydantic."""
    from agents import Agent
    from rb2.adapters.openai import build_connection_tools

    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=conn_user,
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="live-token"),
        expires_at=_future(hours=1),
    )
    tools = await build_connection_tools(_app_with_fake_tools(db_conn), _user_context(conn_user))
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
    from rb2.adapters.openai import build_connection_tools

    conns = connections_catalog()
    conns._db = db_conn
    store = ConnectionGrantStore(db_conn)
    for connection_id in ("google-calendar", "google-drive"):
        conns.add(connection_id, display_name=connection_id, resolver=_resolver())
        conns.tools(connection_id)(_FakeCalendarTools)
        await store.upsert_grant(
            scope_key=conn_user,
            connection_id=connection_id,
            credential_data=_credential_data(access_token="live-token"),
            expires_at=_future(hours=1),
        )

    tools = await build_connection_tools(conns, _user_context(conn_user))
    assert sorted(t.name for t in tools) == ["google-calendar__do_thing", "google-drive__do_thing"]


# --- the Claude edge (: same core resolution, wrapped as an in-process MCP server) -


async def test_claude_empty_without_grant(db_conn, conn_user, google_creds):
    from rb2.adapters.claude import build_connection_tools

    assert await build_connection_tools(_app_with_fake_tools(db_conn), _user_context(conn_user)) == (None, [])
    assert await build_connection_tools(_app_with_fake_tools(db_conn), None) == (None, [])


async def test_claude_wraps_methods_as_namespaced_mcp_tools(db_conn, conn_user, google_creds):
    """The Claude edge wraps each connected tool method as a namespaced in-process MCP tool and
    returns its ``mcp__connections__<conn>__<tool>`` allowed_tools identifier — the proof a
    connection reaches a Claude turn, the same core resolution the other two SDKs use."""
    from rb2.adapters.claude import build_connection_tools

    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=conn_user,
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="live-token"),
        expires_at=_future(hours=1),
    )
    server, allowed = await build_connection_tools(_app_with_fake_tools(db_conn), _user_context(conn_user))
    assert server is not None
    assert allowed == ["mcp__connections__google-calendar__do_thing"]


async def test_claude_tool_handler_returns_is_error_on_bad_args():
    """A hallucinated/malformed model call (wrong kwargs) comes back as a tool error, not an exception
    that breaks the Claude turn — the raw MCP handler has no SDK-level tool-error handling of its own.
    No DB: exercises the wrapper directly."""
    from rb2.adapters.claude.connected_tools import _as_sdk_tool
    from rb2.connections.tools import ToolSpec, describe_tools

    instance = _FakeCalendarTools("tok")
    described = next(s for s in describe_tools(_FakeCalendarTools, "google-calendar") if s.method_name == "do_thing")
    sdk_tool, _ = _as_sdk_tool(ToolSpec(**vars(described), handler=instance.do_thing))

    assert await sdk_tool.handler({"x": "hi"}) == {"content": [{"type": "text", "text": "hi"}]}

    bad = await sdk_tool.handler({"wrong_kwarg": "boom"})  # do_thing has no such parameter
    assert bad["is_error"] is True
    assert "failed" in bad["content"][0]["text"]


def test_claude_adapter_takes_the_catalog_explicitly():
    """The Claude adapter is handed the connection catalog at construction (``connections=``) —
    the explicit replacement for the old ``needs_connections`` back-injection of the whole app."""
    from rb2.adapters.claude import ClaudeAgentAdapter

    conns = _app_with_fake_tools()
    adapter = ClaudeAgentAdapter(model="claude-x", connections=conns)
    assert adapter.connections is conns
    assert ClaudeAgentAdapter(model="claude-x").connections is None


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
    from rb2.adapters.claude import ClaudeAgentAdapter, build_connection_tools

    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=conn_user,
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="live-token"),
        expires_at=_future(hours=1),
    )
    _, allowed = await build_connection_tools(_app_with_fake_tools(db_conn), _user_context(conn_user))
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
    from rb2.adapters.pydantic import build_connection_tools

    toolsets = await build_connection_tools(app, user_context)
    return {name.rsplit("__", 1)[-1] for toolset in toolsets for name in toolset.tools}


async def _openai_surface(app, user_context) -> set[str]:
    from rb2.adapters.openai import build_connection_tools

    tools = await build_connection_tools(app, user_context)
    return {tool.name.rsplit("__", 1)[-1] for tool in tools}  # strip the <connection_id>__ prefix


async def _claude_surface(app, user_context) -> set[str]:
    from rb2.adapters.claude import build_connection_tools

    _, allowed = await build_connection_tools(app, user_context)
    return {name.rsplit("__", 1)[-1] for name in allowed}  # strip the mcp__connections__<conn>__ prefix


@pytest.mark.parametrize(
    "surface",
    [_pydantic_surface, _openai_surface, _claude_surface],
    ids=["pydantic", "openai", "claude"],
)
async def test_same_tool_class_surfaces_through_every_adapter(surface, db_conn, conn_user, google_creds):
    """One connection, one tool class, resolved once in core — and its ``do_thing`` method surfaces as
    a callable tool through each SDK's renderer. The executable proof of the whole exercise."""
    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=conn_user,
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
    from rb2.adapters.claude import build_connection_tools as claude_tools
    from rb2.adapters.openai import build_connection_tools as openai_tools
    from rb2.adapters.pydantic import build_connection_tools as pydantic_toolsets
    from rb2.connections.tools import validation_errors

    assert validation_errors({"google-calendar": _EveryShapeTools}) == []  # core says: servable

    app = connections_catalog()
    app._db = db_conn
    app.add("google-calendar", display_name="Cal", resolver=_resolver())
    app.tools("google-calendar")(_EveryShapeTools)
    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=conn_user,
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="live-token"),
        expires_at=_future(hours=1),
    )
    user = _user_context(conn_user)
    expected = {"primitives", "arrays", "choices", "optionals"}

    toolsets = await pydantic_toolsets(app, user)
    assert {name.rsplit("__", 1)[-1] for ts in toolsets for name in ts.tools} == expected

    tools = await openai_tools(app, user)  # this is where `dict` used to blow up
    assert {t.name.rsplit("__", 1)[-1] for t in tools} == expected

    server, allowed = await claude_tools(app, user)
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
        scope_key=conn_user,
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
    from rb2.adapters.pydantic import build_connection_tools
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
        scope_key=conn_user,
        connection_id="google-calendar",
        credential_data=_credential_data(access_token="live-token"),
        expires_at=_future(hours=1),
    )

    resolved = await resolve_connected_tools(app, _user_context(conn_user))
    assert [tool.connection_id for tool in resolved] == ["google-calendar"]  # the healthy one survives
    assert await build_connection_tools(app, _user_context(conn_user))  # and the turn still gets tools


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
            scope_key=conn_user,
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
    from rb2.adapters.pydantic import build_connection_tools

    app = await _app_with_two_colliding_connections(db_conn, conn_user)
    toolsets = await build_connection_tools(app, _user_context(conn_user))
    assert len(toolsets) == 2

    agent = Agent(TestModel(), toolsets=toolsets)
    result = await agent.run("go")  # raised UserError before the tools were qualified
    assert result.output is not None


async def test_openai_two_connections_sharing_a_method_name_stay_distinct(db_conn, conn_user, google_creds):
    """The OpenAI edge flattens every connection into one list, so an unqualified name would collide
    into a single tool and the model would silently reach the wrong provider."""
    from rb2.adapters.openai import build_connection_tools

    app = await _app_with_two_colliding_connections(db_conn, conn_user)
    tools = await build_connection_tools(app, _user_context(conn_user))
    assert sorted(t.name for t in tools) == ["google-calendar__do_thing", "google-drive__do_thing"]


async def test_claude_two_connections_sharing_a_method_name_stay_distinct(db_conn, conn_user, google_creds):
    """Both connections share one in-process MCP server, so the same collision applies there."""
    from rb2.adapters.claude import build_connection_tools

    app = await _app_with_two_colliding_connections(db_conn, conn_user)
    server, allowed = await build_connection_tools(app, _user_context(conn_user))
    assert server is not None
    assert sorted(allowed) == [
        "mcp__connections__google-calendar__do_thing",
        "mcp__connections__google-drive__do_thing",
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
    app = build_fastapi_app(adapters={}, db=db_conn, extensions={"connections": _catalog_extension(catalog)})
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

    assert _grant_rows_for(db_conn, conn_user) == []
