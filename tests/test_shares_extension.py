"""The ``shares`` extension's own seams (ADR 0059): the ``AccessPolicy`` it contributes, the
``augment_conversation_list`` enrichment that carries "Shared with you", the lazy pending-share
claim, and the ``on_erase`` sweep that replaced core's inline one.

``test_serve_shares.py`` covers the sharing *behaviour* (grants, links, pending invites, the write
gate) and keeps doing so after the move. What is tested here is only what the extraction newly puts
at risk: the boundary between core and the extension.
"""

from __future__ import annotations

import pytest
import rb2.shares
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
from rb2.core.store import AguiStore, Permission
from rb2.history.blobs import RecordBlobStore, record_blob_refs
from rb2.serve.app import build_fastapi_app
from rb2.serve.configuration import resolve_extensions
from rb2.serve.identity import Principal, get_principal
from rb2.shares import store as store_module
from rb2.shares.store import (
    CONVERSATION_SHARES,
    PENDING_SHARES,
    SHARE_LINKS,
    ConversationShareStore,
    erase_conversation,
)

_EMBED_SECRET = "test-shares-ext-secret"
_STUB_STAMP = MemoryStamp(sdk="stub", version="1")


@pytest.fixture
def stub_adapter():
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

    return StubAdapter()


def _run(thread_id: str, text: str = "hello") -> dict:
    return {
        "threadId": thread_id,
        "runId": "run-1",
        "messages": [{"id": "u1", "role": "user", "content": text}],
        "tools": [],
        "context": [],
        "state": None,
        "forwardedProps": {"agent": "stub"},
    }


def _bearer(user_id: str, tenant: str) -> dict[str, str]:
    return signed_user_headers(user_id, tenant)


def _grant(db_conn, tenant, conversation_id="c1", grantee="bob", owner="alice", permission=Permission.READ):
    ConversationShareStore(db_conn).create_share(
        tenant, conversation_id, grantee, granted_by=owner, permission=permission
    )


@pytest.fixture
def share_client(db_conn, tenant, monkeypatch, stub_adapter):
    monkeypatch.setenv("EMBED_SIGNING_SECRET", _EMBED_SECRET)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    # Reply grants are off by default (ADR 0152); this suite's write grants need it on.
    extensions = resolve_extensions(overrides={"shares": rb2.shares.shares(allow_reply_grants=True)})
    app = build_fastapi_app(adapters={"stub": stub_adapter}, db=db_conn, extensions=extensions)
    with TestClient(app) as client:
        yield client


# --- blob visibility through the real policy ------------------------------------------------------


def test_a_grantee_cannot_download_a_blob_from_a_conversation_they_were_not_granted(share_client, db_conn, tenant):
    """A grant is per conversation, and blob visibility follows the *link*, not the person: being
    a grantee somewhere must not turn into a tenant-wide read of every artifact."""
    share_client.post("/agui", json=_run("shared"), headers=_bearer("alice", tenant))
    share_client.post("/agui", json=_run("private"), headers=_bearer("alice", tenant))

    ref = RecordBlobStore(db_conn).put(b"other conversation's artifact", "text/plain", tenant_id=tenant)
    with db_conn.write_sync("core") as txn:
        record_blob_refs(txn, tenant, "private", [ref], link=True)
    blob_id = ref.removeprefix("blob://")

    _grant(db_conn, tenant, conversation_id="shared")

    assert share_client.get(f"/blobs/{blob_id}", headers=_bearer("bob", tenant)).status_code == 404


# --- request shapes --------------------------------------------------------------------------------


def test_an_invite_with_an_unknown_field_is_rejected(share_client, tenant):
    """``extra="forbid"`` on the request models, the house style every other extension follows: a
    client must not be able to smuggle a tenant/user claim past the endpoint, and identity comes
    from the ``Principal`` alone. A behaviour change for any client that was sending stray fields —
    they used to be dropped silently."""
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    response = share_client.post(
        "/api/conversations/invites",
        json={
            "conversation_id": "c1",
            "email": "bob@acme.com",
            "permission": "read",
            "tenant_id": "someone-elses-tenant",
        },
        headers=_bearer("alice", tenant),
    )
    assert response.status_code == 422


# --- the conversation list, assembled across the seam ---------------------------------------------


def test_the_shared_with_you_rows_are_appended_after_the_owned_rows(share_client, db_conn, tenant):
    """Core lists what the caller owns; the extension's ``augment_conversation_list`` appends what
    was shared with them. The wire shape and the owned-then-shared order must be exactly what one
    core-side function produced before the split."""
    share_client.post("/agui", json=_run("mine"), headers=_bearer("bob", tenant))
    share_client.post("/agui", json=_run("hers"), headers=_bearer("alice", tenant))
    _grant(db_conn, tenant, conversation_id="hers", permission=Permission.WRITE)

    rows = share_client.get("/api/conversations", headers=_bearer("bob", tenant)).json()["conversations"]

    assert [row["conversation_id"] for row in rows] == ["mine", "hers"]
    assert rows[0]["owned"] is True and rows[0]["shared_by"] is None
    assert rows[1]["owned"] is False
    assert rows[1]["permission"] == "write"
    assert rows[1]["shared_by"] == "alice"
    assert rows[1]["unseen"] is True


def test_the_owner_sees_which_of_their_conversations_have_left_their_hands(share_client, db_conn, tenant):
    """The owner's half of the split: core lists a conversation the same way whether or not anyone
    else can reach it, so the extension stamps the reach onto their own rows. A pending invite
    counts as a person — the invitee holds it the moment they sign in, and until then the owner
    must not read the row as private."""
    share_client.post("/agui", json=_run("private"), headers=_bearer("alice", tenant))
    share_client.post("/agui", json=_run("granted"), headers=_bearer("alice", tenant))
    share_client.post("/agui", json=_run("invited"), headers=_bearer("alice", tenant))
    _grant(db_conn, tenant, conversation_id="granted")
    ConversationShareStore(db_conn).upsert_pending_share(tenant, "invited", "carol@acme.com", "alice", Permission.READ)

    rows = share_client.get("/api/conversations", headers=_bearer("alice", tenant)).json()["conversations"]
    reach = {row["conversation_id"]: (row.get("shared_with"), row.get("org_link")) for row in rows}

    # Absent, not zero, on a conversation nobody else can reach: the client defaults it.
    assert reach["private"] == (None, None)
    assert reach["granted"] == (1, False)
    assert reach["invited"] == (1, False)


def test_an_expired_invite_is_not_a_person_the_conversation_is_shared_with(share_client, db_conn, tenant, monkeypatch):
    """The two reads of one fact had drifted: the owner's share panel hides an invite the claim
    would no longer honour, while the sidebar's reach counted every pending row — so the same
    conversation read as "shared with 1 person" beside a panel showing nobody pending."""
    monkeypatch.setattr(store_module, "pending_share_ttl_days", lambda: 0)  # written already lapsed
    share_client.post("/agui", json=_run("invited"), headers=_bearer("alice", tenant))
    store = ConversationShareStore(db_conn)
    store.upsert_pending_share(tenant, "invited", "carol@acme.com", "alice", Permission.READ)

    rows = share_client.get("/api/conversations", headers=_bearer("alice", tenant)).json()["conversations"]
    row = next(r for r in rows if r["conversation_id"] == "invited")

    assert row.get("shared_with") is None  # nobody can reach it — the row is private again
    assert store.list_pending_shares(tenant, "invited", "alice") == []  # and the panel agrees


def test_a_conversations_reach_is_the_owners_alone_and_never_rides_a_shared_row(share_client, db_conn, tenant):
    """A grantee learns nothing about who else holds the conversation — the stamp is applied to the
    rows core listed as owned, and a shared row is appended after it."""
    share_client.post("/agui", json=_run("hers"), headers=_bearer("alice", tenant))
    _grant(db_conn, tenant, conversation_id="hers")

    rows = share_client.get("/api/conversations", headers=_bearer("bob", tenant)).json()["conversations"]

    assert [row["conversation_id"] for row in rows] == ["hers"]
    assert rows[0]["owned"] is False
    assert "shared_with" not in rows[0]


async def test_reach_is_stamped_on_owned_rows_however_the_payload_was_assembled(db_conn, tenant):
    """The test above proves the *effect* in the one arrangement core produces: owned rows first,
    shared rows appended after the stamp runs. That left the scoping resting on statement order —
    the list it stamped was "every row here so far", owner-only because of where the block sat, not
    because of anything about the rows. Move the block, or let another extension's hook append rows
    before this one runs, and other owners' reach lands on rows the caller merely holds.

    So: hand the hook a payload that already contains a shared row, which is the arrangement that
    order alone cannot survive. The rows are held by reference because the hook mutates in place and
    appends a "shared with you" row for the same conversation — keying the result by id would read
    the appended row and prove nothing.
    """
    from rb2.shares.access import SharesHooks

    store = ConversationShareStore(db_conn)
    agui = AguiStore(db_conn, sdk="stub")
    agui.ensure_conversation(tenant, "hers", user_id="alice")
    agui.ensure_conversation(tenant, "his", user_id="bob")
    store.create_share(tenant, "hers", "bob", granted_by="alice")
    store.create_share(tenant, "his", "carol", granted_by="bob")

    alices_row = {"conversation_id": "hers", "owned": False, "shared_by": "alice"}
    bobs_row = {"conversation_id": "his", "owned": True}
    bob = Principal(user_id="bob", tenant_key=tenant, anonymous=False)

    await SharesHooks().augment_conversation_list(bob, db_conn, {"conversations": [alices_row, bobs_row]})

    # Alice's conversation is reachable by one person (bob) — but that is not bob's to be told.
    assert "shared_with" not in alices_row
    assert "org_link" not in alices_row
    # ...while his own row still gets the stamp, which is what the block is for.
    assert bobs_row["shared_with"] == 1


def test_opening_a_shared_conversation_clears_the_new_share_badge(share_client, db_conn, tenant):
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    _grant(db_conn, tenant)
    bob = _bearer("bob", tenant)

    assert share_client.get("/api/conversations", headers=bob).json()["conversations"][0]["unseen"] is True
    share_client.get("/api/conversations/replay", params={"conversation_id": "c1"}, headers=bob)
    assert share_client.get("/api/conversations", headers=bob).json()["conversations"][0]["unseen"] is False


# --- the lazy pending-share claim ------------------------------------------------------------------


@pytest.fixture
def email_client(db_conn, tenant, monkeypatch, stub_adapter):
    """A principal carrying a *verified* email — embed tokens never do, and only a verified address
    may claim a share addressed to it."""
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    app = build_fastapi_app(adapters={"stub": stub_adapter}, db=db_conn)
    current: dict[str, Principal] = {}

    def as_user(user_id: str, *, email: str | None = None, verified: bool = True) -> None:
        current["p"] = Principal(user_id=user_id, tenant_key=tenant, email=email, email_verified=verified)

    as_user("alice", email="alice@acme.com")
    app.dependency_overrides[get_principal] = lambda: current["p"]
    with TestClient(app) as client:
        yield client, as_user


def test_a_pending_share_is_claimed_lazily_on_the_first_permission_check(email_client, db_conn, tenant):
    """Core no longer calls ``_claim_pending_shares``; the extension claims inside its own
    permission check. A deep link opened before the sidebar has ever loaded must still resolve —
    that is the path with no list call to hang the claim off."""
    client, as_user = email_client
    client.post("/agui", json=_run("c1"))
    client.post(
        "/api/conversations/invites", json={"conversation_id": "c1", "email": "bob@acme.com", "permission": "read"}
    )

    # Bob has never listed anything; his first act is opening the conversation directly.
    as_user("bob", email="bob@acme.com")
    assert client.get("/api/conversations/replay", params={"conversation_id": "c1"}).status_code == 200

    with db_conn.read() as view:
        assert view.get(CONVERSATION_SHARES, (tenant, "c1", "bob")) is not None


def test_an_unverified_address_still_never_claims_a_pending_share(email_client, db_conn, tenant):
    client, as_user = email_client
    client.post("/agui", json=_run("c1"))
    client.post(
        "/api/conversations/invites", json={"conversation_id": "c1", "email": "bob@acme.com", "permission": "read"}
    )

    as_user("bob", email="bob@acme.com", verified=False)
    assert client.get("/api/conversations/replay", params={"conversation_id": "c1"}).status_code == 404

    with db_conn.read() as view:
        assert view.get(CONVERSATION_SHARES, (tenant, "c1", "bob")) is None


# --- erasure across the seam -----------------------------------------------------------------------


def test_erasing_a_conversation_deletes_its_grants_through_on_erase(share_client, db_conn, tenant):
    """What core used to sweep inline now arrives through the extension's ``on_erase``, inside the
    same transaction — so the erase report still counts the rows and none survive."""
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    alice = _bearer("alice", tenant)
    _grant(db_conn, tenant)
    share_client.post(
        "/api/conversations/invites", json={"conversation_id": "c1", "email": "nobody@acme.com"}, headers=alice
    )
    share_client.post(
        "/api/conversations/share-links", json={"conversation_id": "c1", "permission": "read"}, headers=alice
    )

    assert share_client.delete("/api/conversations", params={"conversation_id": "c1"}, headers=alice).status_code == 204

    with db_conn.read() as view:
        assert view.prefix(CONVERSATION_SHARES, tenant, "c1") == []
        assert view.prefix(PENDING_SHARES, tenant, "c1") == []


def test_erasing_a_conversation_leaves_no_claimable_pending_share_behind(email_client, db_conn, tenant):
    """The resurrection the old inline sweep existed to prevent: a pending share outliving its
    conversation and converting into a grant on a gravestone."""
    client, as_user = email_client
    client.post("/agui", json=_run("c1"))
    client.post("/api/conversations/invites", json={"conversation_id": "c1", "email": "bob@acme.com"})
    assert client.delete("/api/conversations", params={"conversation_id": "c1"}).status_code == 204

    as_user("bob", email="bob@acme.com")
    client.get("/api/conversations")

    with db_conn.read() as view:
        assert view.get(CONVERSATION_SHARES, (tenant, "c1", "bob")) is None


def test_core_erase_no_longer_names_any_share_table(db_conn, tenant):
    """Core's erase report must stop carrying sharing keys of its own — they belong to whatever the
    extension's ``on_erase`` returns, and only when it is installed."""
    from rb2.history.retention import erase_conversation

    AguiStore(db_conn, sdk="stub").ensure_conversation(tenant, "c1", user_id="alice")
    counts = erase_conversation(db_conn, tenant, "c1", extension_erasers=None)

    assert "shares" not in counts
    assert "share_links" not in counts
    assert "pending_shares" not in counts


def test_the_extensions_on_erase_reports_what_it_deleted(db_conn, tenant):
    """The hook's own contract, independent of the route: it returns ``{table: rows}`` for the
    erase report."""
    AguiStore(db_conn, sdk="stub").ensure_conversation(tenant, "c1", user_id="alice")
    _grant(db_conn, tenant)

    with db_conn.write_sync("shares") as txn:
        counts = erase_conversation(txn, tenant, "c1")

    assert counts[CONVERSATION_SHARES.name] == 1
    with db_conn.read() as view:
        assert view.prefix(CONVERSATION_SHARES, tenant, "c1") == []


def test_an_org_link_row_dies_with_its_conversation(share_client, db_conn, tenant):
    """``share_links`` is token-keyed, not tenant-keyed — the one table the sweep has to reach
    through an index rather than a prefix, and therefore the one most likely to be missed."""
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    alice = _bearer("alice", tenant)
    token = share_client.post(
        "/api/conversations/share-links", json={"conversation_id": "c1", "permission": "read"}, headers=alice
    ).json()["token"]

    share_client.delete("/api/conversations", params={"conversation_id": "c1"}, headers=alice)

    with db_conn.read() as view:
        assert view.get(SHARE_LINKS, (token,)) is None


@pytest.mark.asyncio
async def test_org_links_can_be_disabled_without_removing_individual_grants(share_client, db_conn, tenant):
    import rb2.shares
    from rb2.serve.application import RagbitsApp

    share_client.post("/agui", json=_run("configured"), headers=_bearer("alice", tenant))
    store = ConversationShareStore(db_conn)
    store.upsert_org_link(tenant, "configured", "alice", Permission.WRITE)
    ref = RecordBlobStore(db_conn).put(b"private", "text/plain", tenant_id=tenant)
    with db_conn.write_sync("core") as txn:
        record_blob_refs(txn, tenant, "configured", [ref], link=True)
    # The option travels inside the extension object: handing it over leaves nothing on the app.
    app = RagbitsApp()
    before = dict(vars(app))
    configured = rb2.shares.shares(org_links=False)
    app.use(configured)
    assert {k: v for k, v in vars(app).items() if k != "_extension_overrides"} == {
        k: v for k, v in before.items() if k != "_extension_overrides"
    }
    assert app._resolve_extensions()["shares"] is configured
    policy = configured.access()
    reader = Principal(user_id="bob", tenant_key=tenant)
    assert configured.config() == {
        "org_links": False,
        "allow_reply_grants": False,
        "user_suggest": False,
        "notifies": False,
        "recipient_note": None,
        "recipient_domains": None,
    }
    assert policy.permission(db_conn, reader, "configured", is_owner=False) == Permission.NONE
    assert not policy.blob_is_visible(db_conn, reader, ref)
    store.create_share(tenant, "configured", "bob", "alice", Permission.READ)
    assert policy.permission(db_conn, reader, "configured", is_owner=False) == Permission.READ
    assert policy.blob_is_visible(db_conn, reader, ref)
    listed = await configured.conversation_reads.augment_conversation_list(reader, db_conn, {"conversations": []})
    assert listed["conversations"][0]["permission"] == "read"
    default = rb2.shares.extension()
    assert default.config() == {
        "org_links": True,
        "allow_reply_grants": False,
        "user_suggest": False,
        "notifies": False,
        "recipient_note": None,
        "recipient_domains": None,
    }
    # The org link says write, but reply grants are off by default: the link reaches, read-only.
    assert default.access().permission(db_conn, reader, "configured", is_owner=False) == Permission.READ
    enabled = rb2.shares.shares(allow_reply_grants=True)
    assert enabled.access().permission(db_conn, reader, "configured", is_owner=False) == Permission.WRITE


@pytest.fixture(autouse=True)
def launcher_application_identity(application_launcher):
    return application_launcher
