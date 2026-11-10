"""The two application seams around sharing — the user suggester behind ``GET /api/conversations/share-suggestions``
and the notifier told after a grant — plus the recipient's ``DELETE /api/conversations/shared``.

Driven with signed launcher identity, as ``test_serve_shares.py`` is: every share route 503s under
the dev escape hatch, and the suggester is handed the caller's principal.
"""

from __future__ import annotations

import asyncio

import pytest
from ag_ui.core import (
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
)
from fastapi.testclient import TestClient
from launcher_credential import signed_user_headers
from rb2.core.adapter import AppCut, MemoryStamp
from rb2.core.extension import discover_extensions
from rb2.core.store import Permission
from rb2.serve.app import build_fastapi_app
from rb2.shares import ShareEvent, SuggestedUser, shares
from rb2.shares.store import CONVERSATION_SHARES, ConversationShareStore
from rb2.web import WebChannel

_EMBED_SECRET = "test-shares-adapters-secret"
_STUB_STAMP = MemoryStamp(sdk="stub", version="1")


class StubAdapter:
    sdk = "stub"

    def stream(self, ctx):
        return self._gen(ctx)

    async def _gen(self, ctx):
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        yield TextMessageStartEvent(message_id="m1", role="assistant")
        yield TextMessageContentEvent(message_id="m1", delta="hi")
        yield TextMessageEndEvent(message_id="m1")
        ctx.memory_outcome = AppCut(full=b"[]", stamp=_STUB_STAMP)
        ctx.usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
        ctx.provider, ctx.model = "stub", "stub-1"
        yield RunFinishedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)


def _run(thread_id: str) -> dict:
    return {
        "threadId": thread_id,
        "runId": "run-1",
        "messages": [{"id": "u1", "role": "user", "content": "hello"}],
        "tools": [],
        "context": [],
        "state": None,
        "forwardedProps": {"agent": "stub"},
    }


def _bearer(user_id: str, tenant: str) -> dict[str, str]:
    return signed_user_headers(user_id, tenant)


class Suggester:
    def __init__(self, users):
        self.users = users
        self.calls = []

    async def __call__(self, principal, query, *, limit):
        self.calls.append((principal.user_id, query, limit))
        return [u for u in self.users if query.lower() in u.email.lower()]


class Notifier:
    def __init__(self, *, fail: bool = False):
        self.fail = fail
        self.events: list[ShareEvent] = []

    async def __call__(self, event: ShareEvent) -> None:
        if self.fail:
            raise RuntimeError("chat is down")
        self.events.append(event)


@pytest.fixture
def make_client(db_conn, monkeypatch):
    monkeypatch.setenv("EMBED_SIGNING_SECRET", _EMBED_SECRET)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)

    def _make(**options):
        extensions = discover_extensions()
        extensions["shares"] = shares(**options)
        app = build_fastapi_app(
            adapters={"stub": StubAdapter()}, db=db_conn, extensions={"web": WebChannel().extension(), **extensions}
        )
        return TestClient(app)

    return _make


# --- suggestions -------------------------------------------------------------------------------------

SUGGEST = "/api/conversations/share-suggestions"


def test_suggestions_come_from_the_application_and_leave_the_caller_out(make_client, tenant):
    suggester = Suggester(
        [
            SuggestedUser(email="bob@acme.com", name="Bob", user_id="bob"),
            SuggestedUser(email="alice@acme.com", name="Alice", user_id="alice"),
            SuggestedUser(email="bobby@acme.com"),
        ]
    )
    with make_client(suggest_users=suggester) as client:
        assert client.get("/api/config").json()["features"]["shares"]["user_suggest"] is True
        response = client.get(SUGGEST, params={"q": " bo "}, headers=_bearer("alice", tenant))
    assert response.status_code == 200
    assert response.json() == {
        "users": [
            {"email": "bob@acme.com", "name": "Bob", "user_id": "bob"},
            {"email": "bobby@acme.com", "name": None, "user_id": None},
        ]
    }
    assert suggester.calls == [("alice", "bo", 11)]  # stripped, and one over the cap to detect overflow


def test_suggestions_are_capped_and_a_broken_suggester_answers_nothing(make_client, tenant):
    many = Suggester([SuggestedUser(email=f"u{i}@acme.com") for i in range(30)])
    with make_client(suggest_users=many) as client:
        assert len(client.get(SUGGEST, headers=_bearer("alice", tenant)).json()["users"]) == 10

    async def broken(principal, query, *, limit):
        raise RuntimeError("directory offline")

    with make_client(suggest_users=broken) as client:
        assert client.get(SUGGEST, params={"q": "x"}, headers=_bearer("alice", tenant)).json() == {"users": []}


def test_without_a_suggester_the_route_answers_an_empty_list_and_says_so_in_config(make_client, tenant, monkeypatch):
    with make_client() as client:
        assert client.get("/api/config").json()["features"]["shares"]["user_suggest"] is False
        assert client.get(SUGGEST, params={"q": "b"}, headers=_bearer("alice", tenant)).json() == {"users": []}
    # And, like every share route, it is configuration-refused under the dev escape hatch.
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    with make_client() as client:
        assert client.get(SUGGEST, params={"q": "b"}).status_code == 503


def test_shares_refuses_a_non_callable_seam():
    with pytest.raises(TypeError):
        shares(suggest_users="nope")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        shares(notify=42)  # type: ignore[arg-type]


# --- notifications ------------------------------------------------------------------------------------


def _drain(client) -> None:
    """Notifiers run as tracked background tasks; give the loop a turn to run them."""
    tasks = getattr(client.app.state, "background_tasks", None)
    if not tasks:
        return
    portal = client.portal  # the TestClient's anyio portal drives the app's loop
    portal.call(lambda: asyncio.gather(*list(tasks)))


def test_the_notifier_is_told_after_a_pending_invite_with_the_owner_named(make_client, tenant, db_conn):
    notifier = Notifier()
    with make_client(notify=notifier, allow_reply_grants=True) as client:
        client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
        response = client.post(
            "/api/conversations/invites",
            json={"conversation_id": "c1", "email": "Bob@acme.com", "permission": "write"},
            headers=_bearer("alice", tenant),
        )
        assert response.status_code == 200 and response.json()["status"] == "pending"
        _drain(client)
    (event,) = notifier.events
    assert event == ShareEvent(
        tenant_id=tenant,
        conversation_id="c1",
        conversation_title=event.conversation_title,
        owner_user_id="alice",
        owner_email=None,
        owner_name=None,
        recipient_email="bob@acme.com",
        recipient_user_id=None,
        permission="write",
        status="pending",
    )


def test_a_notifier_that_raises_never_fails_the_owners_request(make_client, tenant, db_conn):
    with make_client(notify=Notifier(fail=True)) as client:
        client.post("/agui", json=_run("c2"), headers=_bearer("alice", tenant))
        response = client.post(
            "/api/conversations/invites",
            json={"conversation_id": "c2", "email": "bob@acme.com"},
            headers=_bearer("alice", tenant),
        )
        assert response.status_code == 200
        _drain(client)
    # The invite is on record regardless.
    assert ConversationShareStore(db_conn).list_pending_shares(tenant, "c2", "alice")[0]["email"] == "bob@acme.com"


def test_a_non_owner_is_refused_before_anyone_is_told(make_client, tenant):
    notifier = Notifier()
    with make_client(notify=notifier) as client:
        client.post("/agui", json=_run("c3"), headers=_bearer("alice", tenant))
        response = client.post(
            "/api/conversations/invites",
            json={"conversation_id": "c3", "email": "bob@acme.com"},
            headers=_bearer("mallory", tenant),
        )
        assert response.status_code == 404
        _drain(client)
    assert notifier.events == []


# --- leaving a shared conversation ----------------------------------------------------------------------


def test_a_recipient_can_leave_a_conversation_shared_with_them(make_client, tenant, db_conn):
    with make_client() as client:
        client.post("/agui", json=_run("c4"), headers=_bearer("alice", tenant))
        ConversationShareStore(db_conn).create_share(
            tenant, "c4", "bob", granted_by="alice", permission=Permission.READ
        )
        assert (
            client.get(
                "/api/conversations/replay", params={"conversation_id": "c4"}, headers=_bearer("bob", tenant)
            ).status_code
            == 200
        )

        response = client.delete(
            "/api/conversations/shared", params={"conversation_id": "c4"}, headers=_bearer("bob", tenant)
        )
        assert response.status_code == 204
        assert (
            client.get(
                "/api/conversations/replay", params={"conversation_id": "c4"}, headers=_bearer("bob", tenant)
            ).status_code
            == 404
        )
        # Idempotent, and no oracle: leaving again, or leaving something never shared, is the same 204.
        assert (
            client.delete(
                "/api/conversations/shared", params={"conversation_id": "c4"}, headers=_bearer("bob", tenant)
            ).status_code
            == 204
        )
        assert (
            client.delete(
                "/api/conversations/shared", params={"conversation_id": "nope"}, headers=_bearer("bob", tenant)
            ).status_code
            == 204
        )
    with db_conn.read() as view:
        assert view.get(CONVERSATION_SHARES, (tenant, "c4", "bob")) is None


def test_leaving_drops_only_the_callers_grant(make_client, tenant, db_conn):
    store = ConversationShareStore(db_conn)
    with make_client() as client:
        client.post("/agui", json=_run("c5"), headers=_bearer("alice", tenant))
        store.create_share(tenant, "c5", "bob", granted_by="alice", permission=Permission.READ)
        store.create_share(tenant, "c5", "carol", granted_by="alice", permission=Permission.WRITE)
        # The owner "leaving" their own conversation is a no-op: they hold no grant to drop.
        assert (
            client.delete(
                "/api/conversations/shared", params={"conversation_id": "c5"}, headers=_bearer("alice", tenant)
            ).status_code
            == 204
        )
        assert (
            client.delete(
                "/api/conversations/shared", params={"conversation_id": "c5"}, headers=_bearer("bob", tenant)
            ).status_code
            == 204
        )
    assert [g["grantee_user_id"] for g in store.list_shares(tenant, "c5", "alice")] == ["carol"]


def test_recipient_domain_policy_blocks_invites_and_notifications(make_client, tenant):
    notifier = Notifier()
    with make_client(recipient_domains=("acme.com",), notify=notifier) as client:
        client.post("/agui", json=_run("restricted"), headers=_bearer("alice", tenant))
        for email in ("bob@outside.com", "bob@sub.acme.com", "bob@acme.com.evil.test"):
            response = client.post(
                "/api/conversations/invites",
                headers=_bearer("alice", tenant),
                json={"conversation_id": "restricted", "email": email, "permission": "read"},
            )
            assert response.status_code == 422
        _drain(client)
        assert notifier.events == []
        allowed = client.post(
            "/api/conversations/invites",
            headers=_bearer("alice", tenant),
            json={"conversation_id": "restricted", "email": "bob@ACME.COM", "permission": "read"},
        )
        assert allowed.status_code == 200
        _drain(client)
        assert len(notifier.events) == 1


@pytest.fixture(autouse=True)
def launcher_application_identity(application_launcher):
    return application_launcher


def test_the_owner_can_skip_the_notification_or_send_a_note_with_it(make_client, tenant):
    notifier = Notifier()
    with make_client(notify=notifier) as client:
        client.post("/agui", json=_run("c6"), headers=_bearer("alice", tenant))
        quiet = client.post(
            "/api/conversations/invites",
            json={"conversation_id": "c6", "email": "bob@acme.com", "notify": False, "note": "ignored"},
            headers=_bearer("alice", tenant),
        )
        assert quiet.status_code == 200
        _drain(client)
        assert notifier.events == []
        told = client.post(
            "/api/conversations/invites",
            json={"conversation_id": "c6", "email": "carol@acme.com", "note": "  Check the cost section  "},
            headers=_bearer("alice", tenant),
        )
        assert told.status_code == 200
        _drain(client)
    assert [event.note for event in notifier.events] == ["Check the cost section"]


def test_an_allowed_recipient_domain_is_never_called_outside_the_organization(make_client, tenant):
    with make_client(recipient_domains=("acme.com",)) as client:
        client.post("/agui", json=_run("c7"), headers=_bearer("alice", tenant))
        response = client.post(
            "/api/conversations/invites",
            json={"conversation_id": "c7", "email": "bob@acme.com"},
            headers=_bearer("alice", tenant),
        )
    assert response.json()["status"] == "pending" and response.json()["outside_org"] is False


def test_the_dialog_learns_whether_shares_notify_and_what_recipients_see(make_client):
    with make_client(notify=Notifier(), recipient_note="They read, never reply.") as client:
        config = client.get("/api/config").json()["features"]["shares"]
    assert config["notifies"] is True and config["recipient_note"] == "They read, never reply."


def test_the_dialog_learns_which_recipient_domains_are_allowed(make_client):
    with make_client(recipient_domains=("Acme.com",)) as client:
        config = client.get("/api/config").json()["features"]["shares"]
    assert config["recipient_domains"] == ["acme.com"]


def test_shares_refuses_an_empty_recipient_note():
    with pytest.raises(ValueError):
        shares(recipient_note="  ")
