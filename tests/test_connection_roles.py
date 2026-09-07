"""[ADR 0074] A connection may be gated on an administrator-assigned role.

Two questions have to be answered separately for every gated connection, and both are here:

- *May this person use it at all?* — the administrator's, answered from ``Principal.roles``.
- *Has this person connected their account?* — the user's, answered by the resolver as before.

The gate lives in one function (:func:`rb2.connections.tools.authorized_for`) reached by three
call sites — the tool path, the credential escape hatch, and the routes — so most of these tests are
about the call sites rather than the rule.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from rb2.core.principal import Principal
from rb2.core.registration import UserContext
from rb2.serve.app import build_fastapi_app
from rb2.web import extension as web_extension
from rb2.auth import extension as auth_extension
from rb2.connections import connections
from rb2.auth.session_store import AuthSessionStore
from rb2.auth.tables import ADDRESSES, USERS
from rb2.connections import GOOGLE, OAuth2Resolver, authorized_for
from rb2.core.principal import Principal
from rb2.core.registration import UserContext
from rb2.connections.store import ConnectionGrantStore
from rb2.permissions import extension as permissions_extension

_EMBED_SECRET = "test-embed-secret"
_SCOPE = "https://www.googleapis.com/auth/drive.file"

#: The role the gated connection requires. Deliberately spelled like the connection id, which is how
#: an app would naturally name it — and which is what makes the "an IdP group of the same name
#: confers nothing" case worth keeping honest over in tests/test_identity_roles.py.
_ROLE = "google-drive"


class _Tools:
    def __init__(self, access_token: str) -> None:
        self._token = access_token

    async def save_document(self, name: str) -> str:
        """Save a document.

        Args:
            name: What to call it.
        """
        return f"saved {name}"


def _spec(connection_id: str, *, required_role: str | None) -> ConnectionSpec:
    return ConnectionSpec(
        id=connection_id,
        display_name=connection_id,
        resolver=OAuth2Resolver(provider=GOOGLE, scopes=[_SCOPE], scope_kind="user"),
        required_role=required_role,
    )


def _catalog():
    """One gated connection and one ungated one, so every test can show the gate acting on exactly
    the connection that declares a role and leaving its neighbour alone."""
    catalog = connections_catalog()
    catalog.add(
        "google-drive",
        display_name="Google Drive",
        resolver=_spec("google-drive", required_role=_ROLE).resolver,
        required_role=_ROLE,
    )
    catalog.tools("google-drive")(_Tools)
    catalog.add(
        "google-calendar",
        display_name="Google Calendar",
        resolver=_spec("google-calendar", required_role=None).resolver,
    )
    catalog.tools("google-calendar")(_Tools)
    return catalog


@pytest.fixture
def directory(db_conn):
    """The project's access directory — where an administrator's role assignment lives."""
    created: list[tuple[str, str]] = []
    store = AuthSessionStore(db_conn)

    async def assign(user_id: str, roles: list[str]) -> str:
        email = f"{user_id}@example.com"
        resolved = await store.upsert_user(email=email, name=user_id, email_verified=True)
        user_id = resolved.user_id
        created.append((user_id, email))
        await store.update_user_access(user_id, roles=roles, disabled=False)
        return user_id

    yield assign

    with db_conn.write_sync("auth") as txn:
        for user_id, email in created:
            if txn.get(USERS, (user_id,)) is not None:
                txn.delete(USERS, (user_id,))
                txn.delete(ADDRESSES, (email.strip().lower(),))


@pytest.fixture
def catalog():
    return _catalog()


@pytest.fixture
def client(monkeypatch, tenant, db_conn, catalog):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("EMBED_SIGNING_SECRET", _EMBED_SECRET)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setenv("BASE_URL", "http://localhost:8100")
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    app = build_fastapi_app(
        adapters={},
        db=db_conn,
        extensions={"auth": auth_extension(), "web": web_extension(), "connections": catalog},
    )
    with TestClient(app) as test_client:
        yield test_client


def _bearer(user_id: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {mint_embed_token(user_id=user_id, tenant_key=user_id, secret=_EMBED_SECRET)}"}


def _request(db_conn):
    """The only thing ``_with_project_access`` takes off a request is the app's database."""
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db=db_conn)))


def _uid() -> str:
    return f"roleuser-{uuid.uuid4().hex[:8]}"


# --- the rule itself --------------------------------------------------------------------------------


def test_an_ungated_connection_is_authorized_for_everyone():
    """The default, and the whole of backwards compatibility: an app that declares no role behaves
    exactly as it did before roles could gate anything — including for a caller with no identity."""
    assert authorized_for(_spec("c", required_role=None), None) is True
    assert authorized_for(_spec("c", required_role=None), []) is True


def test_a_gated_connection_needs_the_role_and_refuses_an_unidentified_caller():
    assert authorized_for(_spec("c", required_role=_ROLE), [_ROLE]) is True
    assert authorized_for(_spec("c", required_role=_ROLE), ["something-else"]) is False
    assert authorized_for(_spec("c", required_role=_ROLE), []) is False
    assert authorized_for(_spec("c", required_role=_ROLE), None) is False


# --- the turn path ------------------------------------------------------------------------------------


async def _grant(db_conn, catalog, user_id: str, connection_id: str) -> None:
    """A live, in-date, correctly-scoped grant — the user's half of the answer, already given.

    Callers pass a fresh ``_uid()``: grant rows outlive a test in the session database, and a shared
    id makes one test's seeding read as another's result.
    """
    spec = catalog.connections()[connection_id]
    await ConnectionGrantStore(db_conn).upsert_grant(
        scope_key=spec.resolver.scope_key_for(user_id=user_id, tenant_id="t"),
        connection_id=connection_id,
        credential_data={"access_token": "t", "refresh_token": "r", "token_type": "Bearer", "scopes": [_SCOPE]},
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )


async def test_a_live_grant_yields_no_tools_without_the_role(catalog, db_conn, monkeypatch):
    """The case the whole feature is for: the user *has* connected their Google account and the
    credential is perfectly good, but an administrator has not granted them the role. The gated
    connection contributes nothing; its ungated neighbour, granted the same way, contributes its
    tools — so this is the gate acting per connection, not a turn that failed.
    """
    monkeypatch.setattr(catalog, "_db", db_conn, raising=False)
    user_id = _uid()
    await _grant(db_conn, catalog, user_id, "google-drive")
    await _grant(db_conn, catalog, user_id, "google-calendar")
    context = UserContext(tenant_id="t", conversation_id="c", user_id=user_id, roles=[])

    resolved = await resolve_connected_tools(catalog, context)

    assert [connected.connection_id for connected in resolved] == ["google-calendar"]


async def test_granting_the_role_lets_the_same_grant_through(catalog, db_conn, monkeypatch):
    """The other direction, and why revoking a role does not throw the credential away: re-granting
    the role makes the stored grant work again with no second trip through consent."""
    monkeypatch.setattr(catalog, "_db", db_conn, raising=False)
    user_id = _uid()
    await _grant(db_conn, catalog, user_id, "google-drive")
    context = UserContext(tenant_id="t", conversation_id="c", user_id=user_id, roles=[_ROLE])

    resolved = await resolve_connected_tools(catalog, context)

    assert [connected.connection_id for connected in resolved] == ["google-drive"]
    assert [spec.name for spec in resolved[0].specs] == ["google-drive__save_document"]


async def test_the_gate_runs_before_the_grant_is_read(catalog, db_conn, monkeypatch):
    """A user who once held the role may still have a perfectly good stored credential. The
    administrator's decision has to outrank it, and outrank it without the credential being fetched
    at all — so a revoked role costs nothing and leaks nothing.
    """
    monkeypatch.setattr(catalog, "_db", db_conn, raising=False)
    asked: list[str] = []

    original = OAuth2Resolver.resolve

    async def _spy(self, grant, *, store, scope_key, connection_id):
        asked.append(connection_id)
        return await original(self, grant, store=store, scope_key=scope_key, connection_id=connection_id)

    monkeypatch.setattr(OAuth2Resolver, "resolve", _spy)

    await resolve_connected_tools(catalog, UserContext(tenant_id="t", conversation_id="c", user_id=_uid(), roles=[]))

    assert "google-drive" not in asked  # gated: never even asked
    assert "google-calendar" in asked  # ungated: asked, and answers "not connected"


async def test_the_credential_escape_hatch_is_gated_too(catalog, db_conn, monkeypatch):
    """``connection_credential`` exists for an app calling the provider with its own client — which
    is precisely the path that would otherwise route around the administrator's decision."""
    monkeypatch.setattr(catalog, "_db", db_conn, raising=False)
    context = UserContext(tenant_id="t", conversation_id="c", user_id=_uid(), roles=[])

    assert await connection_credential(catalog, "google-drive", context) is None


# --- the routes ---------------------------------------------------------------------------------------


def test_the_panel_reports_authorized_per_connection(client, directory):
    """What the widget renders from: the gated row is unauthorized, its neighbour is not."""
    import asyncio

    user_id = _uid()
    user_id = asyncio.run(directory(user_id, []))

    rows = {row["id"]: row for row in client.get("/api/connections", headers=_bearer(user_id)).json()["connections"]}

    assert rows["google-drive"]["authorized"] is False
    assert rows["google-calendar"]["authorized"] is True


def test_granting_the_role_flips_authorized(client, directory):
    import asyncio

    user_id = _uid()
    user_id = asyncio.run(directory(user_id, [_ROLE]))

    rows = {row["id"]: row for row in client.get("/api/connections", headers=_bearer(user_id)).json()["connections"]}

    assert rows["google-drive"]["authorized"] is True


def test_authorize_is_403_without_the_role_and_names_it(client, directory):
    """Refused before the provider is touched. Letting an ungranted caller through would walk them
    across a real consent screen and store a real grant that unlocks nothing."""
    import asyncio

    user_id = _uid()
    user_id = asyncio.run(directory(user_id, []))

    response = client.get("/api/connections/google-drive/authorize", headers=_bearer(user_id))

    assert response.status_code == 403
    assert _ROLE in response.json()["detail"]


def test_authorize_succeeds_once_the_role_is_granted(client, directory):
    import asyncio

    user_id = _uid()
    user_id = asyncio.run(directory(user_id, [_ROLE]))

    response = client.get("/api/connections/google-drive/authorize", headers=_bearer(user_id))

    assert response.status_code == 200
    assert "accounts.google.com" in response.json()["authorize_url"]


def test_an_ungated_connection_still_authorizes_without_any_role(client, directory):
    import asyncio

    user_id = _uid()
    user_id = asyncio.run(directory(user_id, []))

    assert client.get("/api/connections/google-calendar/authorize", headers=_bearer(user_id)).status_code == 200


def test_disconnect_is_not_gated_on_the_role(client, directory):
    """Asymmetric with authorize, on purpose. The role decides whether an administrator lets someone
    *use* the connection; withdrawing your own third-party credential is not a use of it. Gating
    this would strand a user whose role was revoked with a live grant at the provider and no way to
    take it back.
    """
    import asyncio

    user_id = _uid()
    user_id = asyncio.run(directory(user_id, []))

    response = client.delete("/api/connections/google-drive", headers=_bearer(user_id))

    assert response.status_code == 200


def test_the_unauthenticated_catalog_does_not_leak_the_role_name(client):
    """``/api/config`` is public. It carries the catalog so the widget can decide whether to show
    the panel at all, and that is all it needs: whether *this* caller may connect is per-user and
    comes from the authenticated route. Publishing the role name here would tell an anonymous
    visitor how this project's access is carved up, for nothing in return.
    """
    payload = client.get("/api/config").json()["connections"]["available"]

    assert {entry["id"] for entry in payload} == {"google-drive", "google-calendar"}
    assert all("required_role" not in entry and "role" not in entry for entry in payload)


# --- the role vocabulary --------------------------------------------------------------------------------


def test_the_catalog_reports_the_roles_it_gates_on(catalog):
    """How an app hands these to whatever assembles its role vocabulary, so that adding a gated
    connection does not also mean typing the role's name into a second place. Without it in the
    vocabulary no administrator can assign it, and the connection is unreachable for everyone."""
    assert catalog.required_roles() == [_ROLE]


async def test_an_idp_group_named_like_the_role_unlocks_nothing(db_conn, directory, catalog):
    """The question ADR 0073 and ADR 0074 exist to answer, asserted across both of them at once.

    Neither half proves it alone: `test_identity_roles.py` shows the group never becomes a role, and
    the tests above show the gate reads roles — but the thing anyone actually wants to know is
    whether a company whose OIDC group happens to be spelled `google-drive` thereby reaches Google
    Drive. It does not, and this walks the whole chain to say so: identity provider -> resolved
    principal -> gate.
    """
    from rb2.auth.identity import _with_project_access

    user_id = _uid()
    user_id = await directory(user_id, [])  # the administrator assigned nothing

    outcome = await _with_project_access(
        _request(db_conn),
        Principal(user_id=user_id, tenant_key="t", groups=[_ROLE, "admin"]),
    )
    principal = outcome.principal

    assert principal.groups == [_ROLE, "admin"]  # the IdP's names survive, untouched
    assert principal.roles == []  # and reach nothing that decides
    assert authorized_for(catalog.connections()["google-drive"], principal.roles) is False
