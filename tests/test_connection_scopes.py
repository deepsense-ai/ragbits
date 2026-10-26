"""[ADR 0074, ADR 0143] A connection may be gated on an administrator's decision.

Two questions have to be answered separately for every gated connection, and both are here:

- *May this person use it at all?* — the administrator's, answered from the **scopes** the caller
  holds (ADR 0103), which an operator grants through whatever roles they built.
- *Has this person connected their account?* — the user's, answered by the resolver as before.

ADR 0074 gated on a role name an app author typed. ADR 0143 makes it a scope the connection
*derives* from its own id (``connections:google-drive``), so the name the gate reads and the name
an operator grants cannot drift apart, and so the thing an operator composes roles out of is the
name of a gate in code rather than a job title.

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
from launcher_credential import signed_user_headers
from rb2.auth import extension as auth_extension
from rb2.auth.session_store import AuthSessionStore
from rb2.auth.tables import ADDRESSES, USERS
from rb2.connections import GOOGLE, OAuth2Resolver, authorized_for, connection_scope
from rb2.connections import connections as connections_catalog
from rb2.connections.base import ConnectionSpec
from rb2.connections.store import ConnectionGrantStore
from rb2.connections.tools import connection_credential, resolve_connected_tools
from rb2.core.principal import Principal
from rb2.core.registration import UserContext
from rb2.permissions import PermissionStore
from rb2.permissions import extension as permissions_extension
from rb2.serve.app import build_fastapi_app
from rb2.web import WebChannel

_EMBED_SECRET = "test-embed-secret"
_SCOPE = "https://www.googleapis.com/auth/drive.file"

#: The scope the gated connection requires — derived from its id, never typed. Spelled out here so
#: a test reads the same string the console would show an operator.
_GATE = "connections:google-drive"


class _Tools:
    def __init__(self, access_token: str) -> None:
        self._token = access_token

    async def save_document(self, name: str) -> str:
        """Save a document.

        Args:
            name: What to call it.
        """
        return f"saved {name}"


def _spec(connection_id: str, *, restricted: bool) -> ConnectionSpec:
    return ConnectionSpec(
        id=connection_id,
        display_name=connection_id,
        resolver=OAuth2Resolver(provider=GOOGLE, scopes=[_SCOPE], scope_kind="user"),
        required_scope=connection_scope(connection_id) if restricted else None,
    )


def _catalog():
    """One gated connection and one ungated one, so every test can show the gate acting on exactly
    the connection that declares a scope and leaving its neighbour alone."""
    catalog = connections_catalog()
    catalog.add(
        "google-drive",
        display_name="Google Drive",
        resolver=_spec("google-drive", restricted=True).resolver,
        restricted=True,
    )
    catalog.tools("google-drive")(_Tools)
    catalog.add(
        "google-calendar",
        display_name="Google Calendar",
        resolver=_spec("google-calendar", restricted=False).resolver,
    )
    catalog.tools("google-calendar")(_Tools)
    return catalog


@pytest.fixture
def directory(db_conn):
    """The project's access directory, and the scope grants beside it.

    Two writes, because they are two decisions: the account exists (``auth/users``), and this person
    holds this scope (``permissions/user_scopes``). A grant is used here rather than a role mapping
    because what is under test is the gate, not how an operator chose to bundle the scope.
    """
    created: list[tuple[str, str]] = []
    store = AuthSessionStore(db_conn)

    async def assign(user_id: str, scopes: list[str]) -> str:
        email = f"{user_id}@example.com"
        resolved = await store.upsert_user(email=email, name=user_id, email_verified=True)
        user_id = resolved.user_id
        created.append((user_id, email))
        await store.update_user_access(user_id, roles=[], disabled=False)
        if scopes:
            await PermissionStore(db_conn, _declarations()).aset_user_scopes(user_id, user_id, scopes, [])
        return user_id

    yield assign

    with db_conn.write_sync("auth") as txn:
        for user_id, email in created:
            if txn.get(USERS, (user_id,)) is not None:
                txn.delete(USERS, (user_id,))
                txn.delete(ADDRESSES, (email.strip().lower(),))


def _declarations():
    """The catalog the app registers: exactly what the connection catalog derived.

    A grant naming a scope outside the catalog is refused by the store and held by nobody
    (ADR 0103), so a test that skipped this would be granting a string that means nothing.
    """
    from rb2.permissions import Declarations

    return Declarations.build(scopes=_catalog().scopes())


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
        extensions={
            "auth": auth_extension(),
            "web": WebChannel().extension(),
            "connections": catalog,
            # The extension that decides scopes. Without it nothing answers the question, and every
            # gated connection is refused for everyone — which is the fail-closed direction, and is
            # what `test_a_deployment_that_decides_no_scopes_refuses_a_gated_connection` asserts.
            "permissions": permissions_extension(declarations=_declarations()),
        },
    )
    with TestClient(app) as test_client:
        yield test_client


def _bearer(user_id: str) -> dict[str, str]:
    return signed_user_headers(user_id, user_id)


def _request(db_conn):
    """The only thing ``_with_project_access`` takes off a request is the app's database."""
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db=db_conn)))


def _uid() -> str:
    return f"scopeuser-{uuid.uuid4().hex[:8]}"


# --- the rule itself --------------------------------------------------------------------------------


def test_an_ungated_connection_is_authorized_for_everyone():
    """The default, and the whole of backwards compatibility: an app that gates nothing behaves
    exactly as it did before a connection could be gated — including for a caller with no identity,
    and for a deployment where nothing answers the question at all."""
    assert authorized_for(_spec("c", restricted=False), None) is True
    assert authorized_for(_spec("c", restricted=False), []) is True


def test_a_gated_connection_needs_the_scope_and_refuses_an_unanswered_question():
    assert authorized_for(_spec("c", restricted=True), [connection_scope("c")]) is True
    assert authorized_for(_spec("c", restricted=True), ["something:else"]) is False
    assert authorized_for(_spec("c", restricted=True), []) is False
    # `None` is "nobody decides scopes here", which must withhold rather than wave through.
    assert authorized_for(_spec("c", restricted=True), None) is False


def test_the_scope_is_derived_from_the_id_and_never_typed():
    """The drift ADR 0143 closes: one id, one scope, computed in one place. An app that spelled the
    name itself could gate on a string no role would ever contain."""
    catalog = _catalog()

    assert catalog.connections()["google-drive"].required_scope == _GATE
    assert catalog.connections()["google-calendar"].required_scope is None
    assert connection_scope("google-drive") == _GATE


def test_an_id_that_could_not_name_a_scope_is_refused_where_it_is_declared():
    """At the call that chose the id, not three frames deep in somebody else's boot — and not never,
    which is what an app that gates on an unusable name would otherwise get."""
    with pytest.raises(ValueError, match="cannot name a scope"):
        connections_catalog().add("Google Drive", display_name="x", restricted=True, resolver=object())


def test_the_deprecated_spelling_still_gates_and_says_so():
    """``required_role`` shipped in ADR 0074 and every use of it named the connection's own id,
    which is exactly what the derived scope is — so it keeps working, warns, and gates on the
    derived name rather than on whatever was typed."""
    catalog = connections_catalog()
    with pytest.deprecated_call():
        catalog.add("google-drive", display_name="x", required_role="anything-at-all", resolver=object())

    assert catalog.connections()["google-drive"].required_scope == _GATE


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


async def test_a_live_grant_yields_no_tools_without_the_scope(catalog, db_conn, monkeypatch):
    """The case the whole feature is for: the user *has* connected their Google account and the
    credential is perfectly good, but an administrator has granted them nothing. The gated
    connection contributes nothing; its ungated neighbour, granted the same way, contributes its
    tools — so this is the gate acting per connection, not a turn that failed.
    """
    monkeypatch.setattr(catalog, "_db", db_conn, raising=False)
    user_id = _uid()
    await _grant(db_conn, catalog, user_id, "google-drive")
    await _grant(db_conn, catalog, user_id, "google-calendar")
    context = UserContext(tenant_id="t", conversation_id="c", user_id=user_id, scopes=[])

    resolved = await resolve_connected_tools(catalog, context)

    assert [connected.connection_id for connected in resolved] == ["google-calendar"]


async def test_granting_the_scope_lets_the_same_grant_through(catalog, db_conn, monkeypatch):
    """The other direction, and why revoking access does not throw the credential away: granting the
    scope again makes the stored grant work with no second trip through consent."""
    monkeypatch.setattr(catalog, "_db", db_conn, raising=False)
    user_id = _uid()
    await _grant(db_conn, catalog, user_id, "google-drive")
    context = UserContext(tenant_id="t", conversation_id="c", user_id=user_id, scopes=[_GATE])

    resolved = await resolve_connected_tools(catalog, context)

    assert [connected.connection_id for connected in resolved] == ["google-drive"]
    assert [spec.name for spec in resolved[0].specs] == ["google-drive__save_document"]


async def test_the_gate_runs_before_the_grant_is_read(catalog, db_conn, monkeypatch):
    """A user who once held the scope may still have a perfectly good stored credential. The
    administrator's decision has to outrank it, and outrank it without the credential being fetched
    at all — so a revoked scope costs nothing and leaks nothing.
    """
    monkeypatch.setattr(catalog, "_db", db_conn, raising=False)
    asked: list[str] = []

    original = OAuth2Resolver.resolve

    async def _spy(self, grant, *, store, scope_key, connection_id):
        asked.append(connection_id)
        return await original(self, grant, store=store, scope_key=scope_key, connection_id=connection_id)

    monkeypatch.setattr(OAuth2Resolver, "resolve", _spy)

    await resolve_connected_tools(catalog, UserContext(tenant_id="t", conversation_id="c", user_id=_uid(), scopes=[]))

    assert "google-drive" not in asked  # gated: never even asked
    assert "google-calendar" in asked  # ungated: asked, and answers "not connected"


async def test_the_credential_escape_hatch_is_gated_too(catalog, db_conn, monkeypatch):
    """``connection_credential`` exists for an app calling the provider with its own client — which
    is precisely the path that would otherwise route around the administrator's decision."""
    monkeypatch.setattr(catalog, "_db", db_conn, raising=False)
    context = UserContext(tenant_id="t", conversation_id="c", user_id=_uid(), scopes=[])

    assert await connection_credential(catalog, "google-drive", context) is None


async def test_a_turn_nobody_published_scopes_for_gets_no_gated_tools(catalog, db_conn, monkeypatch):
    """The roster case: an agent that does not run the permissions extension publishes no scopes, so
    `UserContext.scopes` is empty and a gated connection contributes nothing. Fail closed — a filter
    whose input is missing must not become a filter that passes everything."""
    monkeypatch.setattr(catalog, "_db", db_conn, raising=False)
    user_id = _uid()
    await _grant(db_conn, catalog, user_id, "google-drive")

    resolved = await resolve_connected_tools(catalog, UserContext(tenant_id="t", conversation_id="c", user_id=user_id))

    assert [connected.connection_id for connected in resolved] == []


# --- the routes ---------------------------------------------------------------------------------------


def test_the_panel_reports_authorized_per_connection(client, directory):
    """What the widget renders from: the gated row is unauthorized, its neighbour is not."""
    import asyncio

    user_id = asyncio.run(directory(_uid(), []))

    rows = {row["id"]: row for row in client.get("/api/connections", headers=_bearer(user_id)).json()["connections"]}

    assert rows["google-drive"]["authorized"] is False
    assert rows["google-calendar"]["authorized"] is True


def test_granting_the_scope_flips_authorized(client, directory):
    import asyncio

    user_id = asyncio.run(directory(_uid(), [_GATE]))

    rows = {row["id"]: row for row in client.get("/api/connections", headers=_bearer(user_id)).json()["connections"]}

    assert rows["google-drive"]["authorized"] is True


def test_authorize_is_403_without_the_scope_and_names_it(client, directory):
    """Refused before the provider is touched. Letting an ungranted caller through would walk them
    across a real consent screen and store a real grant that unlocks nothing."""
    import asyncio

    user_id = asyncio.run(directory(_uid(), []))

    response = client.get("/api/connections/google-drive/authorize", headers=_bearer(user_id))

    assert response.status_code == 403
    assert _GATE in response.json()["detail"]


def test_authorize_succeeds_once_the_scope_is_granted(client, directory):
    import asyncio

    user_id = asyncio.run(directory(_uid(), [_GATE]))

    response = client.get("/api/connections/google-drive/authorize", headers=_bearer(user_id))

    assert response.status_code == 200
    assert "accounts.google.com" in response.json()["authorize_url"]


def test_an_ungated_connection_still_authorizes_without_any_scope(client, directory):
    import asyncio

    user_id = asyncio.run(directory(_uid(), []))

    assert client.get("/api/connections/google-calendar/authorize", headers=_bearer(user_id)).status_code == 200


def test_disconnect_is_not_gated_on_the_scope(client, directory):
    """Asymmetric with authorize, on purpose. The scope decides whether an administrator lets someone
    *use* the connection; withdrawing your own third-party credential is not a use of it. Gating
    this would strand a user whose access was revoked with a live grant at the provider and no way to
    take it back.
    """
    import asyncio

    user_id = asyncio.run(directory(_uid(), []))

    response = client.delete("/api/connections/google-drive", headers=_bearer(user_id))

    assert response.status_code == 200


def test_the_unauthenticated_catalog_does_not_leak_the_scope_name(client):
    """``/api/config`` is public. It carries the catalog so the widget can decide whether to show
    the panel at all, and that is all it needs: whether *this* caller may connect is per-user and
    comes from the authenticated route. Publishing the scope here would tell an anonymous visitor
    how this project's access is carved up, for nothing in return.
    """
    payload = client.get("/api/config").json()["connections"]["available"]

    assert {entry["id"] for entry in payload} == {"google-drive", "google-calendar"}
    assert all("required_scope" not in entry and "scope" not in entry for entry in payload)


# --- the scope catalog ----------------------------------------------------------------------------------


def test_the_catalog_reports_the_scopes_it_gates_on(catalog):
    """How an app hands these to the scope catalog, so that adding a gated connection does not also
    mean typing its name into a second place. Without it in the catalog no role can contain it, no
    administrator can grant it, and the connection is unreachable for everyone."""
    assert catalog.scopes() == [(_GATE, "Use the Google Drive connection")]


def test_a_deployment_that_decides_no_scopes_refuses_a_gated_connection(monkeypatch, tenant, db_conn, catalog):
    """No permissions extension installed: nothing answers "what does this caller hold", so a gated
    connection is refused for everyone rather than opened to everyone. The panel says so per row,
    which is what tells an operator to install the extension rather than to blame the connection."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("EMBED_SIGNING_SECRET", _EMBED_SECRET)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setenv("BASE_URL", "http://localhost:8100")
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    app = build_fastapi_app(
        adapters={},
        db=db_conn,
        extensions={"auth": auth_extension(), "web": WebChannel().extension(), "connections": catalog},
    )
    with TestClient(app) as client:
        rows = {
            row["id"]: row for row in client.get("/api/connections", headers=_bearer("nobody")).json()["connections"]
        }

    assert rows["google-drive"]["authorized"] is False
    assert rows["google-calendar"]["authorized"] is True


async def test_an_idp_group_named_like_the_scope_unlocks_nothing(db_conn, directory, catalog):
    """The question ADR 0073, ADR 0074 and ADR 0143 exist to answer, asserted across them at once.

    No half proves it alone: `test_identity_roles.py` shows a group never becomes a role, and the
    tests above show the gate reads scopes — but the thing anyone actually wants to know is whether
    a company whose OIDC group happens to be spelled `connections:google-drive` thereby reaches
    Google Drive. It does not, and this walks the whole chain to say so: identity provider ->
    resolved principal -> gate.
    """
    from rb2.auth.identity import _with_project_access

    user_id = await directory(_uid(), [])  # the administrator granted nothing

    outcome = await _with_project_access(
        _request(db_conn),
        Principal(user_id=user_id, tenant_key="t", groups=[_GATE, "admin"]),
    )
    principal = outcome.principal

    assert principal.groups == [_GATE, "admin"]  # the IdP's names survive, untouched
    assert principal.roles == []  # and reach nothing that decides
    assert authorized_for(catalog.connections()["google-drive"], principal.roles) is False


@pytest.fixture(autouse=True)
def launcher_application_identity(application_launcher):
    return application_launcher
