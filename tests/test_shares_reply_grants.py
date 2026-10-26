"""Reply grants are an application option, off by default (ADR 0152).

Off, no recipient can continue a shared conversation: ``write`` is refused where an owner would
grant it, and every non-owner is capped at ``read`` wherever access is decided — including rows
stored while it was on, which stay in place and apply again if it is switched back. View-only
sharing and the owner are unaffected.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from rb2.core.store import AguiStore, Permission
from rb2.history.stores.base import ConversationOwnershipError
from rb2.serve.app import build_fastapi_app
from rb2.serve.configuration import resolve_extensions
from rb2.serve.identity import Principal
from rb2.shares import shares
from rb2.shares.access import SharesAccess
from rb2.shares.options import SharingOptions
from rb2.shares.store import ConversationShareStore
from rb2.web import WebChannel

from .test_serve_shares import (  # noqa: F401  (stub_adapter is a fixture)
    _EMBED_SECRET,
    _bearer,
    _create_share_link,
    _events_count,
    _replay,
    _run,
    _sse_types,
    stub_adapter,
)


def _on(db) -> ConversationShareStore:
    """A store that may hold ``write`` — how a grant stored while the option was on is made."""
    return ConversationShareStore(db, allow_reply_grants=True)


@pytest.fixture
def default_client(db_conn, tenant, monkeypatch, stub_adapter):  # noqa: F811
    """The app as an application that never mentioned ``allow_reply_grants`` builds it."""
    monkeypatch.setenv("EMBED_SIGNING_SECRET", _EMBED_SECRET)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    app = build_fastapi_app(
        adapters={"stub": stub_adapter},
        db=db_conn,
        extensions={**resolve_extensions(), "web": WebChannel().extension()},
    )
    with TestClient(app) as client:
        yield client


def _invite(client, tenant, permission, *, email="bob@acme.com", user="alice"):
    return client.post(
        "/api/conversations/invites",
        json={"conversation_id": "c1", "email": email, "permission": permission},
        headers=_bearer(user, tenant),
    )


# --- the option itself ---------------------------------------------------------------------------


def test_the_option_is_off_by_default_and_published():
    assert SharingOptions().allow_reply_grants is False
    assert shares().config()["allow_reply_grants"] is False
    assert shares(allow_reply_grants=True).config()["allow_reply_grants"] is True


@pytest.mark.parametrize("bad", [1, "yes", None])
def test_the_option_must_be_a_boolean(bad):
    with pytest.raises(TypeError, match="allow_reply_grants"):
        shares(allow_reply_grants=bad)


def test_the_store_fails_closed_without_the_flag(db_conn, tenant):
    """A call site that forgets the flag must not hand out write."""
    assert ConversationShareStore(db_conn).allow_reply_grants is False


# --- the access decision: one cap, every source --------------------------------------------------


def test_every_non_owner_source_is_capped_and_none_of_it_is_erased(db_conn, tenant):
    store = _on(db_conn)
    for conversation_id in ("grant", "link", "pending"):
        AguiStore(db_conn, sdk="stub").ensure_conversation(tenant, conversation_id, user_id="alice")
    store.create_share(tenant, "grant", "bob", "alice", Permission.WRITE)
    store.upsert_org_link(tenant, "link", "alice", Permission.WRITE)
    store.upsert_pending_share(tenant, "pending", "bob@acme.com", "alice", Permission.WRITE)
    bob = Principal(user_id="bob", tenant_key=tenant, email="bob@acme.com", email_verified=True)

    off = SharesAccess(SharingOptions(allow_reply_grants=False))
    on = SharesAccess(SharingOptions(allow_reply_grants=True))
    for conversation_id in ("grant", "link", "pending"):
        assert on.permission(db_conn, bob, conversation_id, is_owner=False) is Permission.WRITE
        assert off.permission(db_conn, bob, conversation_id, is_owner=False) is Permission.READ
        # Still reaches it: capping is not revoking.
        assert off.permission(db_conn, bob, conversation_id, is_owner=False).can_read
        # And back again, from the very same rows.
        assert on.permission(db_conn, bob, conversation_id, is_owner=False) is Permission.WRITE


def test_the_owner_keeps_write_and_a_stranger_still_gets_nothing(db_conn, tenant):
    AguiStore(db_conn, sdk="stub").ensure_conversation(tenant, "c1", user_id="alice")
    off = SharesAccess(SharingOptions(allow_reply_grants=False))
    alice = Principal(user_id="alice", tenant_key=tenant)
    mallory = Principal(user_id="mallory", tenant_key=tenant)
    assert off.permission(db_conn, alice, "c1", is_owner=True) is Permission.WRITE
    assert off.permission(db_conn, mallory, "c1", is_owner=False) is Permission.NONE


def test_a_read_grant_is_the_same_on_or_off(db_conn, tenant):
    AguiStore(db_conn, sdk="stub").ensure_conversation(tenant, "c1", user_id="alice")
    ConversationShareStore(db_conn).create_share(tenant, "c1", "bob", "alice", Permission.READ)
    bob = Principal(user_id="bob", tenant_key=tenant)
    for flag in (False, True):
        assert (
            SharesAccess(SharingOptions(allow_reply_grants=flag)).permission(db_conn, bob, "c1", is_owner=False)
            is Permission.READ
        )


def test_a_write_grant_stored_before_the_cap_cannot_land_a_turn_after_it(db_conn, tenant):
    """The turn gate re-asks the policy under the turn lock, so switching the option off stops a run
    that started while it was on — the same path a mid-stream revoke takes."""
    from ag_ui.core import RunAgentInput
    from rb2.core.adapter import TurnContext
    from rb2.core.runtime import _persist_turn

    AguiStore(db_conn, sdk="stub").ensure_conversation(tenant, "c1", user_id="alice")
    _on(db_conn).create_share(tenant, "c1", "bob", "alice", Permission.WRITE)

    def persist(access: SharesAccess, run_id: str) -> int | None:
        ctx = TurnContext(
            tenant_id=tenant,
            conversation_id="c1",
            run_input=RunAgentInput(
                thread_id="c1", run_id=run_id, messages=[], tools=[], context=[], state=None, forwarded_props={}
            ),
            principal=Principal(user_id="bob", tenant_key=tenant),
            owner_user_id="alice",
        )
        return _persist_turn(
            db_conn, "stub", run_id, ctx, [{"type": "TEXT_MESSAGE_CONTENT"}], {"input_tokens": 1}, "hi", "active",
            access=access,
        )  # fmt: skip

    on = SharesAccess(SharingOptions(allow_reply_grants=True))
    off = SharesAccess(SharingOptions(allow_reply_grants=False))
    before = _events_count(db_conn, tenant)
    assert persist(on, "r1") is not None and _events_count(db_conn, tenant) > before  # positive control
    landed = _events_count(db_conn, tenant)
    with pytest.raises(ConversationOwnershipError):  # a drop is an exception (ADR 0056)
        persist(off, "r2")
    assert _events_count(db_conn, tenant) == landed
    assert persist(on, "r3") is not None  # restored from the same rows


# --- the routes ----------------------------------------------------------------------------------


def test_a_write_invite_is_refused_and_nothing_is_stored(default_client, tenant):
    default_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))

    response = _invite(default_client, tenant, "write")

    assert response.status_code == 403
    assert response.json()["detail"] == "Granting write access is disabled"
    listing = default_client.get(
        "/api/conversations/shares", params={"conversation_id": "c1"}, headers=_bearer("alice", tenant)
    ).json()
    assert listing["shares"] == [] and listing["pending"] == []


def test_a_read_invite_still_works(default_client, tenant):
    default_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))

    response = _invite(default_client, tenant, "read")

    assert response.status_code == 200 and response.json()["permission"] == "read"


def test_a_non_owner_still_reads_as_not_found_for_a_write_invite(default_client, tenant):
    default_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    assert _invite(default_client, tenant, "write", user="mallory").status_code == 404


def test_changing_a_grantee_to_write_is_refused_but_to_read_is_not(default_client, db_conn, tenant):
    default_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    ConversationShareStore(db_conn).create_share(tenant, "c1", "bob", "alice", Permission.READ)

    def patch(permission):
        return default_client.patch(
            "/api/conversations/shares",
            json={"conversation_id": "c1", "grantee_user_id": "bob", "permission": permission},
            headers=_bearer("alice", tenant),
        )

    assert patch("write").status_code == 403
    assert patch("read").status_code == 204


def test_a_write_org_link_is_refused_but_a_read_one_is_not(default_client, tenant):
    default_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))

    refused = default_client.post(
        "/api/conversations/share-links",
        json={"conversation_id": "c1", "permission": "write"},
        headers=_bearer("alice", tenant),
    )
    assert refused.status_code == 403
    assert _create_share_link(default_client, "c1", "read", headers=_bearer("alice", tenant))


# --- what a recipient and an owner see, end to end -----------------------------------------------


def test_a_stored_write_grant_cannot_post_and_reads_as_read_only(default_client, db_conn, tenant):
    default_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    _on(db_conn).create_share(tenant, "c1", "bob", "alice", Permission.WRITE)
    before = _events_count(db_conn, tenant)

    response = default_client.post("/agui", json=_run("c1", "let me in"), headers=_bearer("bob", tenant))

    assert "RUN_ERROR" in _sse_types(response.text)
    assert _events_count(db_conn, tenant) == before
    replay = _replay(default_client, "c1", headers=_bearer("bob", tenant)).json()
    assert replay["permission"] == "read"  # the transcript still opens
    rows = default_client.get("/api/conversations", headers=_bearer("bob", tenant)).json()["conversations"]
    assert [r["permission"] for r in rows if not r["owned"]] == ["read"]


def test_a_stored_write_link_does_not_open_the_write_path(default_client, db_conn, tenant):
    default_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    _on(db_conn).upsert_org_link(tenant, "c1", "alice", Permission.WRITE)

    response = default_client.post("/agui", json=_run("c1", "let me in"), headers=_bearer("bob", tenant))

    assert "RUN_ERROR" in _sse_types(response.text)
    assert _replay(default_client, "c1", headers=_bearer("bob", tenant)).status_code == 200


def test_the_owner_sees_the_capped_permission_not_the_stored_one(default_client, db_conn, tenant):
    default_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    store = _on(db_conn)
    store.create_share(tenant, "c1", "bob", "alice", Permission.WRITE)
    store.upsert_pending_share(tenant, "c1", "new@acme.com", "alice", Permission.WRITE)
    store.upsert_org_link(tenant, "c1", "alice", Permission.WRITE)

    listing = default_client.get(
        "/api/conversations/shares", params={"conversation_id": "c1"}, headers=_bearer("alice", tenant)
    ).json()

    assert [s["permission"] for s in listing["shares"]] == ["read"]
    assert [p["permission"] for p in listing["pending"]] == ["read"]
    assert listing["link"]["permission"] == "read"


def test_the_owner_can_still_continue_their_own_conversation(default_client, tenant):
    default_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    response = default_client.post("/agui", json=_run("c1", "again"), headers=_bearer("alice", tenant))
    assert "RUN_ERROR" not in _sse_types(response.text)


def test_the_published_feature_config_says_so(default_client, tenant):
    # The route the UI reads its feature switches from.
    config = default_client.get("/api/config", headers=_bearer("alice", tenant))
    assert config.status_code == 200
    assert config.json()["features"]["shares"]["allow_reply_grants"] is False


@pytest.fixture(autouse=True)
def launcher_application_identity(application_launcher):
    return application_launcher
