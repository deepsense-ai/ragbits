"""Conversation sharing (ADR 0017): the ``ConversationShareStore`` grant/link/pending logic and
the conversation-sharing routes plus the ``/api/share-links/{token}`` lookup.

Runs against the shared embedded database (``db_conn`` fixture). Three layers of test:

* **Store level** — the access algebra itself: how owner, per-person grant and org link combine into
  one permission, and the pending-share claim.
* **HTTP with launcher assertions** — routing, ownership 404s, the auth-disabled 503, and the end-to-end
  "recipient can read (and reply in) a shared conversation, and stops when revoked" behaviour, driven
  with signed launcher identity like ``test_serve_connections.py`` (sharing is 503'd under
  ``RAGBITS_AUTH_DISABLED``, so the dev-principal shortcut ``test_serve_api.py`` uses is unavailable).
* **HTTP with an email-bearing principal** — embed tokens deliberately carry no email, so the
  claim-on-sign-in flow is driven through a ``get_principal`` dependency override, which is the only
  way to present a *verified* address to the routes.
"""

from __future__ import annotations

import asyncio
import functools
import json
from datetime import timedelta

import pytest
import rb2.shares
from ag_ui.core import (
    RunAgentInput,
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
)
from fastapi.testclient import TestClient
from launcher_credential import signed_user_headers
from rb2.auth.session_store import AuthSessionStore
from rb2.auth.tables import ADDRESSES, USERS
from rb2.core.adapter import AppCut, MemoryStamp, TurnContext
from rb2.core.store import AguiStore, Permission
from rb2.history import aggregate
from rb2.history.blobs import RecordBlobStore, record_blob_refs
from rb2.history.retention import erase_conversation
from rb2.history.tables import (
    AGUI_EVENTS,
    CONVERSATIONS,
    LLM_CALLS,
    TURNS,
    now_utc,
)
from rb2.serve.app import build_fastapi_app
from rb2.serve.configuration import resolve_extensions
from rb2.serve.identity import Principal, get_principal
from rb2.shares.store import (
    CONVERSATION_SHARES,
    PENDING_SHARES,
    SHARE_LINK_LIVE,
    SHARE_LINKS,
    SHARE_LINKS_BY_CONV,
    ConversationShareStore,
)

#: Stamp for this file's stub adapters — the app records it, nothing asserts on it.
_STUB_STAMP = MemoryStamp(sdk="stub", version="1")

_EMBED_SECRET = "test-shares-secret"


# --- store-level fixtures/helpers ----------------------------------------------------------------

# Reply grants are off by default (ADR 0152); this suite exercises the write path, so it opts in.
# The default itself is pinned in `test_shares_allow_reply_grants.py`.
_store = functools.partial(ConversationShareStore, allow_reply_grants=True)


def _extensions() -> dict:
    return resolve_extensions(overrides={"shares": rb2.shares.shares(allow_reply_grants=True)})


def _make_conv(db_conn, tenant: str, conversation_id: str, owner: str | None) -> None:
    # Identity is set on first insert only (the old ON CONFLICT DO NOTHING); each test's tenant is
    # fresh, so this is always the first insert.
    AguiStore(db_conn, sdk="stub").ensure_conversation(tenant, conversation_id, user_id=owner)


def _perm(store, tenant, conversation_id, user, *, owner=False) -> Permission:
    return store.effective_permission(tenant, conversation_id, user, is_owner=owner)


def _live_link_count(db_conn, tenant: str, conversation_id: str) -> int:
    """Live (unrevoked) org-link rows for a conversation — replaces the old
    ``WHERE revoked_at IS NULL`` count over ``conversation_share_links``."""
    with db_conn.read() as view:
        count = 0
        for key, _ in view.prefix(SHARE_LINKS_BY_CONV, tenant, conversation_id):
            row = view.get(SHARE_LINKS, (key[2],))
            if row is not None and row.get("revoked_at") is None:
                count += 1
        return count


def _expire_pending_shares(db_conn, tenant: str) -> None:
    """Age every pending share of the tenant past its TTL (the old ``UPDATE … SET expires_at``)."""
    with db_conn.write_sync("shares") as txn:
        for key, row in txn.prefix(PENDING_SHARES, tenant):
            row["expires_at"] = now_utc() - timedelta(days=1)
            txn.put(PENDING_SHARES, key, row)


# --- the access algebra: owner OR grant OR org link, highest wins --------------------------------


def test_effective_permission_combines_the_three_sources(db_conn, tenant):
    """The one decision every read and write path defers to. An owner always writes; a grantee gets
    exactly what they were given; a live org link gives its permission to everyone in the tenant;
    someone with none of the three gets nothing."""
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")

    assert _perm(store, tenant, "c1", "alice", owner=True) is Permission.WRITE
    assert _perm(store, tenant, "c1", "stranger") is Permission.NONE

    store.create_share(tenant, "c1", "bob", granted_by="alice", permission=Permission.READ)
    assert _perm(store, tenant, "c1", "bob") is Permission.READ

    store.create_share(tenant, "c1", "carol", granted_by="alice", permission=Permission.WRITE)
    assert _perm(store, tenant, "c1", "carol") is Permission.WRITE

    # The org link reaches everyone in the tenant, including someone with no grant of their own.
    store.upsert_org_link(tenant, "c1", created_by="alice", permission=Permission.READ)
    assert _perm(store, tenant, "c1", "stranger") is Permission.READ


def test_effective_permission_takes_the_highest_of_several_sources(db_conn, tenant):
    """Someone can hold a read grant *and* be covered by a write link. Reaching a conversation two
    ways must not be worse than reaching it one way."""
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    store.create_share(tenant, "c1", "bob", granted_by="alice", permission=Permission.READ)
    store.upsert_org_link(tenant, "c1", created_by="alice", permission=Permission.WRITE)
    assert _perm(store, tenant, "c1", "bob") is Permission.WRITE

    # …and the reverse pairing resolves the same way.
    _make_conv(db_conn, tenant, "c2", owner="alice")
    store.create_share(tenant, "c2", "bob", granted_by="alice", permission=Permission.WRITE)
    store.upsert_org_link(tenant, "c2", created_by="alice", permission=Permission.READ)
    assert _perm(store, tenant, "c2", "bob") is Permission.WRITE


def test_an_org_link_does_not_reach_another_tenant(db_conn, tenant, tenant2):
    """The link's audience *is* its tenant — there is no separate audience check to forget, but that
    also means the tenant scoping had better be in the lookup."""
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    store.upsert_org_link(tenant, "c1", created_by="alice", permission=Permission.WRITE)

    assert _perm(store, tenant2, "c1", "outsider") is Permission.NONE
    assert store.resolve_link(store.get_org_link(tenant, "c1", "alice")["token"], tenant2) is None


def test_an_unrecognised_stored_permission_degrades_to_read(db_conn, tenant):
    """The stored permission is an open set with no constraint, so a value from a future (or buggy)
    writer must never read as WRITE."""
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    store.create_share(tenant, "c1", "bob", granted_by="alice", permission=Permission.WRITE)
    with db_conn.write_sync("shares") as txn:
        row = txn.get(CONVERSATION_SHARES, (tenant, "c1", "bob"))
        row["permission"] = "superuser"
        txn.put(CONVERSATION_SHARES, (tenant, "c1", "bob"), row)
    assert _perm(store, tenant, "c1", "bob") is Permission.READ


# --- ConversationShareStore: grants --------------------------------------------------------------


def test_create_share_is_owner_only_and_idempotent(db_conn, tenant):
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")

    # A non-owner cannot grant — the owned-conversation check yields False (route 404s).
    assert store.create_share(tenant, "c1", "carol", granted_by="mallory") is False
    assert _perm(store, tenant, "c1", "carol") is Permission.NONE

    # The owner can, and re-granting is a clean no-op success.
    assert store.create_share(tenant, "c1", "bob", granted_by="alice") is True
    assert store.create_share(tenant, "c1", "bob", granted_by="alice") is True
    assert _perm(store, tenant, "c1", "bob") is Permission.READ


def test_reinviting_someone_upgrades_their_permission_without_re_badging(db_conn, tenant):
    """ "Invite them again as an editor" is how a permission is raised, and it must not reset the
    seen stamp — a permission change is not a new share to notify about."""
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    store.create_share(tenant, "c1", "bob", granted_by="alice", permission=Permission.READ)
    store.mark_share_seen(tenant, "c1", "bob")

    store.create_share(tenant, "c1", "bob", granted_by="alice", permission=Permission.WRITE)
    assert _perm(store, tenant, "c1", "bob") is Permission.WRITE
    assert store.list_shared_with(tenant, "bob")[0]["seen_at"] is not None


def test_update_share_permission_is_owner_scoped_and_never_creates_a_grant(db_conn, tenant):
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    store.create_share(tenant, "c1", "bob", granted_by="alice", permission=Permission.READ)

    assert store.update_share_permission(tenant, "c1", "bob", "mallory", Permission.WRITE) is False
    assert _perm(store, tenant, "c1", "bob") is Permission.READ

    assert store.update_share_permission(tenant, "c1", "bob", "alice", Permission.WRITE) is True
    assert _perm(store, tenant, "c1", "bob") is Permission.WRITE

    # Nobody was invited, so there is nothing to re-permission — this must not become a back door
    # that grants access without going through create_share's ownership check.
    assert store.update_share_permission(tenant, "c1", "never-invited", "alice", Permission.WRITE) is False
    assert _perm(store, tenant, "c1", "never-invited") is Permission.NONE


def test_delete_share_is_owner_scoped(db_conn, tenant):
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    store.create_share(tenant, "c1", "bob", granted_by="alice")

    # Someone who isn't the granter revokes nothing.
    assert store.delete_share(tenant, "c1", "bob", owner_user_id="mallory") is False
    assert _perm(store, tenant, "c1", "bob") is Permission.READ

    assert store.delete_share(tenant, "c1", "bob", owner_user_id="alice") is True
    assert _perm(store, tenant, "c1", "bob") is Permission.NONE


def test_mark_share_seen_records_first_contact_only(db_conn, tenant):
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    store.create_share(tenant, "c1", "bob", granted_by="alice")
    assert store.list_shared_with(tenant, "bob")[0]["seen_at"] is None

    store.mark_share_seen(tenant, "c1", "bob")
    first = store.list_shared_with(tenant, "bob")[0]["seen_at"]
    assert first is not None

    store.mark_share_seen(tenant, "c1", "bob")
    assert store.list_shared_with(tenant, "bob")[0]["seen_at"] == first  # not re-stamped

    # A no-op for someone with no grant row — nothing was addressed to them to mark.
    store.mark_share_seen(tenant, "c1", "nobody")


def test_list_shares_is_owner_scoped(db_conn, tenant):
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    store.create_share(tenant, "c1", "bob", granted_by="alice")

    assert [g["grantee_user_id"] for g in store.list_shares(tenant, "c1", owner_user_id="alice")] == ["bob"]
    # A non-owner sees nothing (can't distinguish "not yours" from "yours but empty" — the route
    # 404s a non-owner before calling this).
    assert store.list_shares(tenant, "c1", owner_user_id="mallory") == []


# --- owner-scoping is a question about the conversation, not about who granted -------------------
#
# Four methods used to ask `row["granted_by"] == owner_user_id` where the question is "is this
# conversation yours". The two read the same today only because ownership is immutable and every
# mint is `_owns`-gated, so `granted_by` cannot legitimately diverge — but the sidebar
# (`reach_of`) scopes by the conversation, so any row that did diverge was counted there and hidden
# here, and `delete_share` asking the same wrong question meant the owner could not revoke it
# either. These seed such a row directly, which is the only way to make one.


def _grant_from_someone_else(db_conn, tenant: str, conversation_id: str, grantee: str) -> None:
    """A grant row whose ``granted_by`` is not the conversation's owner."""
    store = _store(db_conn)
    store.create_share(tenant, conversation_id, grantee, granted_by="alice")
    with db_conn.write_sync("shares") as txn:
        row = txn.get(CONVERSATION_SHARES, (tenant, conversation_id, grantee))
        row["granted_by"] = "someone-else"
        txn.put(CONVERSATION_SHARES, (tenant, conversation_id, grantee), row)


def test_the_owner_sees_every_grant_on_their_conversation(db_conn, tenant):
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    _grant_from_someone_else(db_conn, tenant, "c1", "bob")

    listed = store.list_shares(tenant, "c1", owner_user_id="alice")

    assert [g["grantee_user_id"] for g in listed] == ["bob"]
    # ...and the panel agrees with the badge, which counts by conversation.
    assert store.reach_of(tenant, ["c1"])["c1"]["people"] == len(listed)


def test_the_owner_can_revoke_a_grant_they_did_not_make(db_conn, tenant):
    """The dangerous half. A grant an owner can see and cannot remove is worse than one they never
    saw: the panel offers a revoke that silently does nothing."""
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    _grant_from_someone_else(db_conn, tenant, "c1", "bob")

    assert store.delete_share(tenant, "c1", "bob", owner_user_id="alice") is True
    assert store.list_shares(tenant, "c1", owner_user_id="alice") == []
    assert store.reach_of(tenant, ["c1"]) == {}


def test_the_owner_can_re_permission_a_grant_they_did_not_make(db_conn, tenant):
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    _grant_from_someone_else(db_conn, tenant, "c1", "bob")

    assert store.update_share_permission(tenant, "c1", "bob", "alice", Permission.WRITE) is True
    assert store.list_shares(tenant, "c1", owner_user_id="alice")[0]["permission"] == "write"


def test_the_owner_can_cancel_a_pending_invite_they_did_not_make(db_conn, tenant):
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    store.upsert_pending_share(tenant, "c1", "new@example.test", granted_by="alice", permission=Permission.READ)
    with db_conn.write_sync("shares") as txn:
        row = txn.get(PENDING_SHARES, (tenant, "c1", "new@example.test"))
        row["granted_by"] = "someone-else"
        txn.put(PENDING_SHARES, (tenant, "c1", "new@example.test"), row)

    assert store.delete_pending_share(tenant, "c1", "new@example.test", owner_user_id="alice") is True
    assert store.list_pending_shares(tenant, "c1", owner_user_id="alice") == []


def test_a_non_owner_still_reads_and_changes_nothing(db_conn, tenant):
    """The scoping got stronger, not looser: everything a non-owner could not do, they still
    cannot."""
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    store.create_share(tenant, "c1", "bob", granted_by="alice")

    assert store.list_shares(tenant, "c1", owner_user_id="mallory") == []
    assert store.update_share_permission(tenant, "c1", "bob", "mallory", Permission.WRITE) is False
    assert store.delete_share(tenant, "c1", "bob", owner_user_id="mallory") is False
    # bob holds a grant on it, which is not ownership either.
    assert store.list_shares(tenant, "c1", owner_user_id="bob") == []
    assert store.delete_share(tenant, "c1", "bob", owner_user_id="bob") is False
    assert [g["grantee_user_id"] for g in store.list_shares(tenant, "c1", owner_user_id="alice")] == ["bob"]


def test_an_erased_conversations_grants_are_not_the_owners_to_read(db_conn, tenant):
    """`_owns` rejects a gravestone; the `granted_by` match admitted one. Erasure sweeps these
    tables, so this is about the window, not a leak that outlives it — but a deleted conversation
    is not one whose shares anyone should still be listing."""
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    store.create_share(tenant, "c1", "bob", granted_by="alice")
    with db_conn.write_sync("core") as txn:
        row = txn.get(CONVERSATIONS, (tenant, "c1"))
        row["status"] = "deleted"
        txn.put(CONVERSATIONS, (tenant, "c1"), row)

    assert store.list_shares(tenant, "c1", owner_user_id="alice") == []
    assert store.delete_share(tenant, "c1", "bob", owner_user_id="alice") is False


# --- "shared with you": the union of grants and org links ---------------------------------------


def test_list_shared_with_lists_personal_grants_not_org_links(db_conn, tenant):
    """The sidebar is the list of conversations someone handed *to me*. An org link is reachable by
    anyone in the tenant holding the URL, so listing it here would push every link-shared
    conversation at every member of the organization unasked — which is not what the share modal
    promises ("anyone in your organization *with the link*"), and under embed tokens the tenant is
    whatever the host chose. The link still resolves for anyone who has it; see ADR 0017."""
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "granted", owner="alice")
    _make_conv(db_conn, tenant, "linked", owner="alice")
    _make_conv(db_conn, tenant, "private", owner="alice")
    _make_conv(db_conn, tenant, "bobs-own", owner="bob")
    store.create_share(tenant, "granted", "bob", granted_by="alice")
    store.upsert_org_link(tenant, "linked", created_by="alice", permission=Permission.WRITE)

    rows = {r["conversation_id"]: r for r in store.list_shared_with(tenant, "bob")}
    # Alice's unshared conversation stays invisible, bob's own is not "shared with" him, and the
    # link-only conversation is reachable by URL without being advertised in his sidebar.
    assert set(rows) == {"granted"}
    assert rows["granted"]["permission"] == "read" and rows["granted"]["via_grant"] is True
    assert rows["granted"]["shared_by"] == "alice"

    # The link is still a live grant — it is only the discoverability that is withheld.
    assert store.effective_permission(tenant, "linked", "bob", is_owner=False).can_write


def test_list_shared_with_collapses_a_double_reach_to_one_row(db_conn, tenant):
    """A grant plus a link on the same conversation is one sidebar row, at the higher permission —
    and still badgeable, because the personal grant is what the badge is about."""
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    store.create_share(tenant, "c1", "bob", granted_by="alice", permission=Permission.READ)
    store.upsert_org_link(tenant, "c1", created_by="alice", permission=Permission.WRITE)

    rows = store.list_shared_with(tenant, "bob")
    assert len(rows) == 1
    assert rows[0]["permission"] == "write"
    assert rows[0]["via_grant"] is True
    assert rows[0]["seen_at"] is None

    # Once opened, the link row's NULL must not resurrect the badge.
    store.mark_share_seen(tenant, "c1", "bob")
    assert store.list_shared_with(tenant, "bob")[0]["seen_at"] is not None


# --- reach: what the owner's sidebar is told ------------------------------------------------------
#
# One batch answer for a whole sidebar. It used to be four native reads per conversation — two
# prefix scans and the two gets behind `_live_link` — over an unpaginated list, re-run on every
# refresh; it is now three tenant-prefixed scans bucketed into dicts. These pin the answer, which
# is the part that must not change.


def test_reach_counts_grants_and_live_invites_and_names_an_open_link(db_conn, tenant):
    store = _store(db_conn)
    for conversation_id in ("granted", "invited", "linked", "both", "private"):
        _make_conv(db_conn, tenant, conversation_id, owner="alice")
    store.create_share(tenant, "granted", "bob", granted_by="alice")
    store.upsert_pending_share(tenant, "invited", "new@example.test", granted_by="alice", permission=Permission.READ)
    store.upsert_org_link(tenant, "linked", created_by="alice", permission=Permission.READ)
    store.create_share(tenant, "both", "bob", granted_by="alice")
    store.upsert_org_link(tenant, "both", created_by="alice", permission=Permission.READ)

    reach = store.reach_of(tenant, ["granted", "invited", "linked", "both", "private"])

    assert reach["granted"] == {"people": 1, "org_link": False}
    assert reach["invited"] == {"people": 1, "org_link": False}
    assert reach["linked"] == {"people": 0, "org_link": True}
    assert reach["both"] == {"people": 1, "org_link": True}
    # Absent, not zero: a conversation nobody else can reach carries no stamp at all.
    assert "private" not in reach


def test_reach_forgets_a_revoked_link_and_a_lapsed_invite(db_conn, tenant, monkeypatch):
    import rb2.shares.store as store_module

    store = _store(db_conn)
    _make_conv(db_conn, tenant, "revoked", owner="alice")
    _make_conv(db_conn, tenant, "lapsed", owner="alice")
    link = store.upsert_org_link(tenant, "revoked", created_by="alice", permission=Permission.READ)
    store.revoke_link(tenant, "revoked", link["token"], owner_user_id="alice")
    monkeypatch.setattr(store_module, "pending_share_ttl_days", lambda: 0)
    store.upsert_pending_share(tenant, "lapsed", "late@example.test", granted_by="alice", permission=Permission.READ)

    assert store.reach_of(tenant, ["revoked", "lapsed"]) == {}


def test_reach_reports_no_org_link_where_the_host_disabled_them(db_conn, tenant):
    """A link pointer that survives on disk reaches nobody once `shares(org_links=False)` is in
    force — `_live_link` answers None for it — so the owner's row must not read "link open"."""
    _make_conv(db_conn, tenant, "linked", owner="alice")
    _store(db_conn).upsert_org_link(tenant, "linked", created_by="alice", permission=Permission.READ)

    assert _store(db_conn).reach_of(tenant, ["linked"])["linked"]["org_link"] is True
    assert ConversationShareStore(db_conn, org_links=False).reach_of(tenant, ["linked"]) == {}


def test_reach_answers_only_about_the_conversations_it_was_asked_about(db_conn, tenant):
    """The scan is tenant-wide now, so what bounds the answer is the id set — this is the check
    that a row belonging to someone else's conversation cannot ride along."""
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "mine", owner="alice")
    _make_conv(db_conn, tenant, "theirs", owner="bob")
    store.create_share(tenant, "mine", "carol", granted_by="alice")
    store.create_share(tenant, "theirs", "carol", granted_by="bob")

    assert set(store.reach_of(tenant, ["mine"])) == {"mine"}
    assert store.reach_of(tenant, []) == {}


def test_reach_does_not_cross_a_tenant_boundary(db_conn, tenant, tenant2):
    """Same conversation id in two tenants. The scans are prefixed by tenant, and a prefix that
    bled would show up here and nowhere else."""
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    _make_conv(db_conn, tenant2, "c1", owner="alice")
    store.create_share(tenant2, "c1", "bob", granted_by="alice")

    assert store.reach_of(tenant, ["c1"]) == {}
    assert store.reach_of(tenant2, ["c1"])["c1"]["people"] == 1


def test_reach_agrees_with_the_panel_it_sits_beside(db_conn, tenant):
    """The badge and the owner's share panel are two reads of one fact, and a reader sees both at
    once. Whatever changes, they change together."""
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    store.create_share(tenant, "c1", "bob", granted_by="alice")
    store.create_share(tenant, "c1", "carol", granted_by="alice")
    store.upsert_pending_share(tenant, "c1", "new@example.test", granted_by="alice", permission=Permission.READ)

    people = store.reach_of(tenant, ["c1"])["c1"]["people"]
    panel = store.list_shares(tenant, "c1", owner_user_id="alice")
    pending = store.list_pending_shares(tenant, "c1", owner_user_id="alice")

    assert people == len(panel) + len(pending) == 3


# --- the org link: the row IS the grant ----------------------------------------------------------


def test_concurrent_mints_cannot_leave_a_second_live_link(db_conn, tenant):
    """The owner's panel renders one token, so a second live row would be an org-wide grant they can
    neither see nor revoke. "At most one live link" is structural now — ``share_link_live`` is keyed
    by the conversation and the database has ONE exclusive writer — so two racing mints (a
    double-clicked "Create link", two open tabs) serialize: whichever lands second re-permissions the
    first one's row instead of inserting a second."""
    import threading

    _make_conv(db_conn, tenant, "c1", owner="alice")
    barrier, minted = threading.Barrier(2), []

    def mint() -> None:
        barrier.wait(timeout=10)
        minted.append(_store(db_conn).upsert_org_link(tenant, "c1", "alice", Permission.READ))

    threads = [threading.Thread(target=mint) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert _live_link_count(db_conn, tenant, "c1") == 1
    # Both callers were handed the surviving token, so neither is holding a URL that quietly works
    # while being invisible to the owner.
    assert {m["token"] for m in minted} == {_store(db_conn).get_org_link(tenant, "c1", "alice")["token"]}


def test_org_link_is_owner_only_and_single(db_conn, tenant):
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")

    assert store.upsert_org_link(tenant, "c1", created_by="mallory", permission=Permission.READ) is None

    first = store.upsert_org_link(tenant, "c1", created_by="alice", permission=Permission.READ)
    assert first is not None and first["permission"] is Permission.READ
    assert _live_link_count(db_conn, tenant, "c1") == 1


def test_re_permissioning_the_link_keeps_its_token(db_conn, tenant):
    """The token is a URL people have already pasted somewhere. Switching read↔write must not
    invalidate every copy of it — rotating is a separate, explicit revoke-then-create."""
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")

    first = store.upsert_org_link(tenant, "c1", created_by="alice", permission=Permission.READ)
    second = store.upsert_org_link(tenant, "c1", created_by="alice", permission=Permission.WRITE)
    assert second["token"] == first["token"]
    assert _perm(store, tenant, "c1", "anyone") is Permission.WRITE


def test_revoking_the_link_withdraws_access_from_everyone_at_once(db_conn, tenant):
    """The headline behaviour change from the redemption era: there are no per-redeemer grants left
    behind, so one revoke is the whole story."""
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    link = store.upsert_org_link(tenant, "c1", created_by="alice", permission=Permission.READ)
    assert _perm(store, tenant, "c1", "bob") is Permission.READ
    assert _perm(store, tenant, "c1", "carol") is Permission.READ

    assert store.revoke_link(tenant, "c1", link["token"], owner_user_id="alice") is True
    assert _perm(store, tenant, "c1", "bob") is Permission.NONE
    assert _perm(store, tenant, "c1", "carol") is Permission.NONE
    assert store.resolve_link(link["token"], tenant) is None


def test_revoking_the_link_leaves_personal_grants_alone(db_conn, tenant):
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    link = store.upsert_org_link(tenant, "c1", created_by="alice", permission=Permission.READ)
    store.create_share(tenant, "c1", "bob", granted_by="alice", permission=Permission.WRITE)

    store.revoke_link(tenant, "c1", link["token"], owner_user_id="alice")
    assert _perm(store, tenant, "c1", "bob") is Permission.WRITE  # given per person, revoked per person
    assert _perm(store, tenant, "c1", "carol") is Permission.NONE


def test_revoke_link_is_owner_scoped(db_conn, tenant):
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    link = store.upsert_org_link(tenant, "c1", created_by="alice", permission=Permission.READ)
    assert store.revoke_link(tenant, "c1", link["token"], owner_user_id="mallory") is False
    assert _perm(store, tenant, "c1", "bob") is Permission.READ


# --- pending shares: an address with no account yet ----------------------------------------------


def test_pending_share_is_claimed_on_the_addresss_first_sign_in(db_conn, tenant):
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    assert store.upsert_pending_share(tenant, "c1", "New@Acme.com", "alice", Permission.WRITE) is True

    # Nothing is granted while it is merely pending — the read path never consults the table.
    assert _perm(store, tenant, "c1", "google_new") is Permission.NONE

    assert store.claim_pending_shares(tenant, "google_new", "new@acme.com") == 1
    assert _perm(store, tenant, "c1", "google_new") is Permission.WRITE
    # Claimed rows are consumed, so a second sign-in is a no-op rather than a re-grant.
    assert store.claim_pending_shares(tenant, "google_new", "new@acme.com") == 0
    assert store.list_pending_shares(tenant, "c1", "alice") == []


def test_pending_share_matching_is_case_insensitive_and_owner_scoped(db_conn, tenant):
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    assert store.upsert_pending_share(tenant, "c1", "x@acme.com", "mallory", Permission.READ) is False

    store.upsert_pending_share(tenant, "c1", "  MiXeD@Acme.COM ", "alice", Permission.READ)
    assert [p["email"] for p in store.list_pending_shares(tenant, "c1", "alice")] == ["mixed@acme.com"]
    assert store.claim_pending_shares(tenant, "google_m", "MIXED@ACME.com") == 1


def test_reinviting_a_pending_address_updates_it_in_place(db_conn, tenant):
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    store.upsert_pending_share(tenant, "c1", "new@acme.com", "alice", Permission.READ)
    store.upsert_pending_share(tenant, "c1", "new@acme.com", "alice", Permission.WRITE)

    pending = store.list_pending_shares(tenant, "c1", "alice")
    assert len(pending) == 1 and pending[0]["permission"] == "write"


@pytest.mark.parametrize("expiry", ["past", "absent", "null"])
def test_an_expired_pending_share_is_neither_claimable_nor_shown_as_waiting(db_conn, tenant, expiry):
    """A pending share bounds its own wait: the email-bound invite links it
    replaced expired, and an address that never signs in would otherwise sit in the owner's panel as
    "waiting for first sign-in" forever."""
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    store.upsert_pending_share(tenant, "c1", "slow@acme.com", "alice", Permission.WRITE)
    assert len(store.list_pending_shares(tenant, "c1", "alice")) == 1

    with db_conn.write_sync("shares") as txn:
        key = (tenant, "c1", "slow@acme.com")
        row = txn.get(PENDING_SHARES, key)
        if expiry == "absent":
            del row["expires_at"]
        else:
            row["expires_at"] = None if expiry == "null" else now_utc() - timedelta(days=1)
        txn.put(PENDING_SHARES, key, row)

    assert store.list_pending_shares(tenant, "c1", "alice") == []  # not shown as still waiting
    assert store.claim_pending_shares(tenant, "google_slow", "slow@acme.com") == 0
    assert _perm(store, tenant, "c1", "google_slow") is Permission.NONE
    # The dead row is swept by the claim, so a stale address stops accumulating rows.
    with db_conn.read() as view:
        assert view.prefix(PENDING_SHARES, tenant) == []


def test_re_inviting_a_pending_address_restarts_its_clock(db_conn, tenant):
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    store.upsert_pending_share(tenant, "c1", "slow@acme.com", "alice", Permission.READ)
    _expire_pending_shares(db_conn, tenant)
    assert store.list_pending_shares(tenant, "c1", "alice") == []

    store.upsert_pending_share(tenant, "c1", "slow@acme.com", "alice", Permission.WRITE)
    pending = store.list_pending_shares(tenant, "c1", "alice")
    assert len(pending) == 1 and pending[0]["permission"] == "write"
    assert store.claim_pending_shares(tenant, "google_slow", "slow@acme.com") == 1


def test_cancelling_a_pending_share_is_owner_scoped_and_idempotent(db_conn, tenant):
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    store.upsert_pending_share(tenant, "c1", "new@acme.com", "alice", Permission.READ)

    assert store.delete_pending_share(tenant, "c1", "new@acme.com", "mallory") is False
    assert store.delete_pending_share(tenant, "c1", "NEW@acme.com", "alice") is True
    assert store.delete_pending_share(tenant, "c1", "new@acme.com", "alice") is False
    assert store.claim_pending_shares(tenant, "google_new", "new@acme.com") == 0


def test_claiming_never_grants_on_an_erased_conversation_or_to_its_owner(db_conn, tenant):
    """Erasure sweeps pending rows, but a row surviving a race must not resurrect as a grant on a
    gravestone — nor make the owner a grantee of their own conversation."""
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "dead", owner="alice")
    _make_conv(db_conn, tenant, "mine", owner="google_new")
    store.upsert_pending_share(tenant, "dead", "new@acme.com", "alice", Permission.READ)
    store.upsert_pending_share(tenant, "mine", "new@acme.com", "google_new", Permission.READ)
    with db_conn.write_sync("core") as txn:  # simulate the gravestone the race leaves behind
        row = txn.get(CONVERSATIONS, (tenant, "dead"))
        row["status"] = "deleted"
        txn.put(CONVERSATIONS, (tenant, "dead"), row)

    assert store.claim_pending_shares(tenant, "google_new", "new@acme.com") == 0
    assert _perm(store, tenant, "dead", "google_new") is Permission.NONE
    # Both pending rows are swept either way — neither will ever become claimable.
    assert store.list_pending_shares(tenant, "mine", "google_new") == []


def test_claiming_leaves_an_existing_grant_alone(db_conn, tenant):
    """A pending row and a real grant can coexist if the address was invited before *and* after the
    person signed in. The claim must not downgrade what they already hold."""
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    store.create_share(tenant, "c1", "google_new", granted_by="alice", permission=Permission.WRITE)
    store.upsert_pending_share(tenant, "c1", "new@acme.com", "alice", Permission.READ)

    store.claim_pending_shares(tenant, "google_new", "new@acme.com")
    assert _perm(store, tenant, "c1", "google_new") is Permission.WRITE


def test_claiming_an_empty_or_blank_address_does_nothing(db_conn, tenant):
    assert _store(db_conn).claim_pending_shares(tenant, "u", "   ") == 0


# --- blobs ---------------------------------------------------------------------------------------


def test_blob_is_shared_through_a_grant_or_an_org_link(db_conn, tenant):
    store = _store(db_conn)
    _make_conv(db_conn, tenant, "c1", owner="alice")
    ref = RecordBlobStore(db_conn).put(b"artifact", "text/plain", tenant_id=tenant)
    with db_conn.write_sync("core") as txn:  # the server's own materialization point: link=True
        record_blob_refs(txn, tenant, "c1", [ref], link=True)

    assert store.blob_is_shared_with(tenant, ref, "bob") is False
    store.create_share(tenant, "c1", "bob", granted_by="alice")
    assert store.blob_is_shared_with(tenant, ref, "bob") is True

    # And someone with no grant reaches it once the org link is open, matching the transcript.
    assert store.blob_is_shared_with(tenant, ref, "carol") is False
    link = store.upsert_org_link(tenant, "c1", created_by="alice", permission=Permission.READ)
    assert store.blob_is_shared_with(tenant, ref, "carol") is True
    store.revoke_link(tenant, "c1", link["token"], owner_user_id="alice")
    assert store.blob_is_shared_with(tenant, ref, "carol") is False


# --- the per-conversation turn gate --------------------------------------------------------------


def test_only_one_turn_at_a_time_may_run_in_a_conversation(tenant):
    """With more than one possible author, two turns can race over the same agent memory. The gate is
    non-blocking, so the second caller is refused rather than queued behind an arbitrarily long run.
    (Replaces the Postgres advisory lock: one process owns the database file, so an in-process set
    is the whole mechanism — released explicitly by the producer's ``finally``, never stranded.)"""
    from rb2.core.runtime import _ActiveTurns

    turns = _ActiveTurns()
    assert turns.try_acquire(tenant, "c1") is True
    assert turns.try_acquire(tenant, "c1") is False
    # A different conversation in the same tenant is unaffected — the gate is per conversation.
    assert turns.try_acquire(tenant, "c2") is True

    turns.release(tenant, "c1")
    assert turns.try_acquire(tenant, "c1") is True
    turns.release(tenant, "never-claimed")  # releasing an unclaimed key is a harmless no-op


# --- HTTP fixtures -------------------------------------------------------------------------------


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


@pytest.fixture
def share_client(db_conn, tenant, monkeypatch, stub_adapter):
    """Real embed-token auth (sharing 503s under RAGBITS_AUTH_DISABLED). Every caller carries a bearer
    minted by :func:`_bearer` naming its user and tenant."""
    monkeypatch.setenv("EMBED_SIGNING_SECRET", _EMBED_SECRET)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    app = build_fastapi_app(adapters={"stub": stub_adapter}, db=db_conn, extensions=_extensions())
    with TestClient(app) as client:
        yield client


@pytest.fixture
def email_client(db_conn, tenant, monkeypatch, stub_adapter):
    """A client whose principal carries a *verified* email, which embed tokens deliberately never do.

    Yields ``(client, as_user)``; call ``as_user(user_id, email=…, verified=…)`` to choose who the
    next requests are. Overriding ``get_principal`` is the only way to reach the claim-on-sign-in
    path from a route test — the dependency itself is covered by the auth package's own tests.
    """
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    app = build_fastapi_app(adapters={"stub": stub_adapter}, db=db_conn, extensions=_extensions())
    current: dict[str, Principal] = {}

    def as_user(user_id: str, *, email: str | None = None, verified: bool = True) -> None:
        current["p"] = Principal(user_id=user_id, tenant_key=tenant, email=email, email_verified=verified)

    as_user("alice", email="alice@acme.com")
    app.dependency_overrides[get_principal] = lambda: current["p"]
    with TestClient(app) as client:
        yield client, as_user


def _bearer(user_id: str, tenant: str) -> dict[str, str]:
    return signed_user_headers(user_id, tenant)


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


def _replay(client, conversation_id: str, **kwargs):
    return client.get("/api/conversations/replay", params={"conversation_id": conversation_id}, **kwargs)


def _rename(client, conversation_id: str, title: str, **kwargs):
    return client.patch("/api/conversations", json={"conversation_id": conversation_id, "title": title}, **kwargs)


def _delete(client, conversation_id: str, **kwargs):
    return client.delete("/api/conversations", params={"conversation_id": conversation_id}, **kwargs)


def _invite(client, conversation_id: str, body: dict, **kwargs):
    return client.post("/api/conversations/invites", json={"conversation_id": conversation_id, **body}, **kwargs)


def _list_shares(client, conversation_id: str, **kwargs):
    return client.get("/api/conversations/shares", params={"conversation_id": conversation_id}, **kwargs)


def _set_share_permission(client, conversation_id: str, grantee_user_id: str, permission: str, **kwargs):
    return client.patch(
        "/api/conversations/shares",
        json={
            "conversation_id": conversation_id,
            "grantee_user_id": grantee_user_id,
            "permission": permission,
        },
        **kwargs,
    )


def _revoke_share(client, conversation_id: str, grantee_user_id: str, **kwargs):
    return client.delete(
        "/api/conversations/shares",
        params={"conversation_id": conversation_id, "grantee_user_id": grantee_user_id},
        **kwargs,
    )


def _cancel_pending_share(client, conversation_id: str, email: str, **kwargs):
    return client.delete(
        "/api/conversations/pending-shares",
        params={"conversation_id": conversation_id, "email": email},
        **kwargs,
    )


def _create_share_link(client, conversation_id: str, permission: str, **kwargs):
    return client.post(
        "/api/conversations/share-links",
        json={"conversation_id": conversation_id, "permission": permission},
        **kwargs,
    )


def _revoke_share_link(client, conversation_id: str, token: str, **kwargs):
    return client.delete(
        "/api/conversations/share-links",
        params={"conversation_id": conversation_id, "token": token},
        **kwargs,
    )


_SEEDED_USER_IDS: set[str] = set()
#: Addresses seeded alongside them; the address row is a separate key now (ADR 0071).
_SEEDED_ADDRESSES: set[str] = set()


def _seed_user(
    db_conn,
    email: str,
    tenant: str,
    name: str | None = None,
    *,
    email_verified: bool = True,
    opaque_id: str | None = None,
) -> str:
    """Seed a signed-in-user account so an invite-by-email can resolve it; answer its account id.

    The id is *returned* rather than chosen, because an account id is allocated under ADR 0071 —
    a caller that could predict one would be testing a shape the directory can no longer produce.
    Tracked for teardown by the autouse fixture below: ``auth/users`` is not tenant-scoped, so the
    per-test tenant isolation does not reach it. ``email_verified`` defaults True (the common
    signed-in case); only a *verified* address is a resolvable invitee, so pass False to exercise
    the fallback.
    """
    with db_conn.write_sync("auth") as txn:
        # `provider` is named only for a verified row: a provider-named write is a *sign-in*, and a
        # sign-in cannot reach an account with an unverified address (retired record 0069; current contract:
        # ADR 0237). An unverified row is therefore a direct store write, which is exactly what this seeding
        # helper is.
        resolved = AuthSessionStore._upsert_user_in(
            txn,
            email,
            name or email,
            None,
            None,
            "google" if email_verified else None,
            tenant,
            email_verified,
        )
        user_id = resolved.user_id
        if opaque_id is not None:
            # Exercise opaque ids supplied by other directory implementations without making
            # the HTTP surface depend on this implementation's acct_ spelling.
            row = txn.get(USERS, (user_id,))
            txn.delete(USERS, (user_id,))
            txn.put(USERS, (opaque_id,), row)
            address = txn.get(ADDRESSES, (email,))
            address["user_id"] = opaque_id
            txn.put(ADDRESSES, (email,), address)
            user_id = opaque_id
    _SEEDED_USER_IDS.add(user_id)
    _SEEDED_ADDRESSES.add(email.strip().lower())
    return user_id


@pytest.fixture(autouse=True)
def _cleanup_seeded_users(db_conn):
    _SEEDED_USER_IDS.clear()
    _SEEDED_ADDRESSES.clear()
    yield
    with db_conn.write_sync("auth") as txn:
        for uid in _SEEDED_USER_IDS:
            row = txn.get(USERS, (uid,))
            if row is not None:
                txn.delete(USERS, (uid,))
        for address in _SEEDED_ADDRESSES:
            txn.delete(ADDRESSES, (address,))
    _SEEDED_USER_IDS.clear()


def _sse_types(text: str) -> list[str]:
    return [
        json.loads(line[len("data: ") :]).get("type", "") for line in text.splitlines() if line.startswith("data: ")
    ]


def _sse_events(text: str) -> list[dict]:
    return [json.loads(line[len("data: ") :]) for line in text.splitlines() if line.startswith("data: ")]


def _grant(db_conn, tenant, conversation_id="c1", grantee="bob", owner="alice", permission=Permission.READ):
    _store(db_conn).create_share(tenant, conversation_id, grantee, granted_by=owner, permission=permission)


def _events_count(db_conn, tenant, conversation_id="c1") -> int:
    with db_conn.read() as view:
        return len(view.prefix(AGUI_EVENTS, tenant, conversation_id))


# --- HTTP: invites -------------------------------------------------------------------------------


def test_sharing_is_503_under_auth_disabled(db_conn, tenant, monkeypatch, stub_adapter):
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    app = build_fastapi_app(adapters={"stub": stub_adapter}, db=db_conn, extensions=_extensions())
    with TestClient(app) as client:
        assert _invite(client, "c", {"email": "x@y.com"}).status_code == 503
        assert client.get("/api/share-links/tok").status_code == 503


def test_invite_known_user_grants_immediately_and_recipient_can_read(share_client, db_conn, tenant):
    # The invite resolves the *account*, and its id is the one the share is written against —
    # so the bearer has to be that account, not the address it happens to answer to (ADR 0071).
    bob = _seed_user(db_conn, "bob@acme.com", tenant)
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice@acme.com", tenant))

    # Before sharing, bob can't see it.
    assert _replay(share_client, "c1", headers=_bearer(bob, tenant)).status_code == 404

    resp = _invite(share_client, "c1", {"email": "bob@acme.com"}, headers=_bearer("alice@acme.com", tenant))
    assert resp.status_code == 200
    assert resp.json() == {"status": "granted", "grantee_user_id": bob, "permission": "read"}

    # Now bob reads it, marked not-owned, read-only, and with no feedback (ratings stay the owner's).
    got = _replay(share_client, "c1", headers=_bearer(bob, tenant))
    assert got.status_code == 200
    assert got.json()["owned"] is False
    assert got.json()["permission"] == "read"
    assert got.json()["feedback"] == {}

    # And it shows up in bob's list as shared-by-alice, while alice sees it as owned.
    bob_list = share_client.get("/api/conversations", headers=_bearer(bob, tenant)).json()["conversations"]
    assert len(bob_list) == 1
    assert bob_list[0]["conversation_id"] == "c1"
    assert bob_list[0]["owned"] is False
    assert bob_list[0]["shared_by"] == "alice@acme.com"
    alice_list = share_client.get("/api/conversations", headers=_bearer("alice@acme.com", tenant)).json()[
        "conversations"
    ]
    assert alice_list[0]["owned"] is True and alice_list[0]["shared_by"] is None
    assert alice_list[0]["permission"] == "write" and alice_list[0]["unseen"] is False


def test_invite_unknown_email_parks_a_pending_share_and_returns_no_token(share_client, tenant):
    """The point of the reshape: an owner is never handed a credential to relay, so there is nothing
    in the response that could be forwarded to the wrong person."""
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    resp = _invite(
        share_client,
        "c1",
        {"email": "Newcomer@Acme.com", "permission": "write"},
        headers=_bearer("alice", tenant),
    )
    assert resp.status_code == 200
    # `outside_org` is advisory and True here only because the `tenant` fixture is a synthetic id
    # rather than a Workspace domain; see test_invite_flags_an_address_that_can_never_join_this_org.
    assert resp.json() == {
        "status": "pending",
        "email": "newcomer@acme.com",
        "permission": "write",
        "outside_org": True,
    }
    assert "token" not in resp.text

    listing = _list_shares(share_client, "c1", headers=_bearer("alice", tenant)).json()
    assert listing["pending"] == [
        {"email": "newcomer@acme.com", "permission": "write", "created_at": listing["pending"][0]["created_at"]}
    ]


def test_invite_flags_an_address_that_can_never_join_this_org(share_client, tenant):
    """A pending share is only ever claimed by someone whose derived tenant matches, so an address at
    another domain waits forever. Advisory, not a refusal — Workspace domain aliases make a hard
    reject wrong — but the owner has to be told, or the invite just sits at "waiting" forever."""
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    # The `tenant` fixture is a synthetic id, not a domain: a personal-account tenant nobody else can
    # ever sign in under, which is the strongest form of the dead end.
    resp = _invite(share_client, "c1", {"email": "outsider@elsewhere.com"}, headers=_bearer("alice", tenant))
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "pending" and body["outside_org"] is True
    # Still parked, not refused.
    listing = _list_shares(share_client, "c1", headers=_bearer("alice", tenant)).json()
    assert [p["email"] for p in listing["pending"]] == ["outsider@elsewhere.com"]


def test_outside_org_is_false_for_an_address_in_the_owners_domain():
    """A Workspace tenant key *is* the hd domain, so a colleague at that domain is reachable."""
    from rb2.shares.router import _outside_org

    assert _outside_org("acme.com", "bob@acme.com") is False
    assert _outside_org("acme.com", "BOB@Acme.COM") is False
    assert _outside_org("acme.com", "bob@other.com") is True
    # A personal account: the tenant key is a synthetic user id, so nobody else can ever join it.
    assert _outside_org("google_10763", "bob@acme.com") is True


def test_invite_known_but_unverified_user_parks_a_pending_share(share_client, db_conn, tenant):
    """A directory row exists, but its email is unverified — not a resolvable invitee, so the share
    waits instead of granting. It lands only once they sign in with a *verified* copy of the address."""
    _seed_user(db_conn, "bob@acme.com", tenant, email_verified=False)
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    resp = _invite(share_client, "c1", {"email": "bob@acme.com"}, headers=_bearer("alice", tenant))
    assert resp.status_code == 200 and resp.json()["status"] == "pending"
    assert _replay(share_client, "c1", headers=_bearer("bob", tenant)).status_code == 404


def test_invite_known_user_with_unconfirmed_tenant_parks_a_pending_share(share_client, db_conn, tenant):
    """A directory row from before tenant tracking (no tenant_key) can't be granted directly — the
    invite parks instead, and self-heals once they sign in again."""
    old = _seed_user(db_conn, "old@acme.com", tenant)
    with db_conn.write_sync("auth") as txn:  # simulate a pre-tenant_key row
        row = txn.get(USERS, (old,))
        row["tenant_key"] = None
        txn.put(USERS, (old,), row)
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice@acme.com", tenant))

    resp = _invite(share_client, "c1", {"email": "old@acme.com"}, headers=_bearer("alice@acme.com", tenant))
    assert resp.status_code == 200 and resp.json()["status"] == "pending"


def test_invite_other_tenant_user_is_refused(share_client, db_conn, tenant, tenant2):
    _seed_user(db_conn, "out@other.com", tenant2)
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    resp = _invite(share_client, "c1", {"email": "out@other.com"}, headers=_bearer("alice", tenant))
    assert resp.status_code == 400


def test_invite_with_a_malformed_email_is_rejected(share_client, tenant):
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    resp = _invite(share_client, "c1", {"email": "not-an-email"}, headers=_bearer("alice", tenant))
    assert resp.status_code == 400


def test_invite_with_an_oversized_email_is_rejected(share_client, tenant):
    # Past the RFC 5321 length cap — rejected at the model boundary (422) before the regex runs.
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    huge = "a" * 320 + "@acme.com"
    resp = _invite(share_client, "c1", {"email": huge}, headers=_bearer("alice", tenant))
    assert resp.status_code == 422


def test_invite_with_an_unknown_permission_is_rejected(share_client, tenant):
    """The wire vocabulary is closed even though the stored field is open: a client sending something
    else is a bug worth a 422, not a value to store and silently degrade later."""
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    resp = _invite(
        share_client,
        "c1",
        {"email": "bob@acme.com", "permission": "admin"},
        headers=_bearer("alice", tenant),
    )
    assert resp.status_code == 422


def test_inviting_yourself_to_a_conversation_you_do_not_own_404s(share_client, db_conn, tenant):
    """A non-owner's invite must read as 404 like every other non-owner action — including the
    self-invite corner, which must not short-circuit into a fake 'granted' before the ownership
    check has run."""
    _seed_user(db_conn, "mallory@acme.com", tenant)
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))

    resp = _invite(share_client, "c1", {"email": "mallory@acme.com"}, headers=_bearer("mallory", tenant))
    assert resp.status_code == 404


def test_non_owner_cannot_invite_or_list_or_mint(share_client, tenant):
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    mallory = _bearer("mallory", tenant)
    invite = _invite(share_client, "c1", {"email": "x@acme.com"}, headers=mallory)
    assert invite.status_code == 404
    assert _list_shares(share_client, "c1", headers=mallory).status_code == 404
    link = _create_share_link(share_client, "c1", "read", headers=mallory)
    assert link.status_code == 404


def test_sharing_actions_are_capped_per_user(share_client, tenant, monkeypatch):
    """Minting grants is capped per user (ADR 0058): each invite to an address with no account yet
    parks a row that outlives the request by RAGBITS_PENDING_SHARE_TTL_DAYS."""
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    alice = _bearer("alice", tenant)
    monkeypatch.setenv("RAGBITS_SHARE_ACTIONS_PER_HOUR", "2")

    assert _invite(share_client, "c1", {"email": "a@acme.com"}, headers=alice).status_code == 200
    # The mint route counts against the same window: it is the same act, and a cap one route wide
    # is a cap the other route walks around.
    assert _create_share_link(share_client, "c1", "read", headers=alice).status_code == 200

    refused = _invite(share_client, "c1", {"email": "b@acme.com"}, headers=alice)
    assert refused.status_code == 429
    assert 0 < int(refused.headers["Retry-After"]) <= 3600

    # Bob's allowance is untouched — and a spent window does not block reading the conversation.
    share_client.post("/agui", json=_run("c2"), headers=_bearer("bob", tenant))
    assert _invite(share_client, "c2", {"email": "c@acme.com"}, headers=_bearer("bob", tenant)).status_code == 200
    assert _replay(share_client, "c1", headers=alice).status_code == 200


def test_share_link_lookups_are_capped_separately(share_client, tenant, monkeypatch):
    """Resolving a link is ordinary reading, so it gets its own, higher ceiling rather than spending
    the mint allowance. The cap bounds the per-request lookup; it is not what protects the token,
    which is 32 random bytes."""
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    alice = _bearer("alice", tenant)
    token = _create_share_link(share_client, "c1", "read", headers=alice).json()["token"]

    monkeypatch.setenv("RAGBITS_SHARE_LOOKUPS_PER_HOUR", "1")
    assert share_client.get(f"/api/share-links/{token}", headers=alice).status_code == 200
    assert share_client.get(f"/api/share-links/{token}", headers=alice).status_code == 429
    # Minting still works: the two caps are independent.
    assert _create_share_link(share_client, "c1", "write", headers=alice).status_code == 200


def test_sharing_routes_address_an_opaque_conversation_and_grantee_id(share_client, db_conn, tenant):
    """Every sharing operation reaches ids containing ``/`` without treating them as URL syntax."""
    conversation_id = "tenant/acme/c1"
    grantee_user_id = "oidc/acme/bob"
    owner = _bearer("alice", tenant)
    bob = _bearer(grantee_user_id, tenant)
    _seed_user(db_conn, "bob@acme.com", tenant, opaque_id=grantee_user_id)
    share_client.post("/agui", json=_run(conversation_id), headers=owner)

    assert (
        _invite(
            share_client,
            conversation_id,
            {"email": "bob@acme.com", "permission": "read"},
            headers=owner,
        ).status_code
        == 200
    )
    listing = _list_shares(share_client, conversation_id, headers=owner).json()
    assert [share["grantee_user_id"] for share in listing["shares"]] == [grantee_user_id]

    assert (
        _set_share_permission(share_client, conversation_id, grantee_user_id, "write", headers=owner).status_code == 204
    )
    assert _replay(share_client, conversation_id, headers=bob).json()["permission"] == "write"
    assert _revoke_share(share_client, conversation_id, grantee_user_id, headers=owner).status_code == 204
    assert _replay(share_client, conversation_id, headers=bob).status_code == 404

    pending_email = "team/one@example.com"
    assert _invite(share_client, conversation_id, {"email": pending_email}, headers=owner).status_code == 200
    assert _cancel_pending_share(share_client, conversation_id, pending_email, headers=owner).status_code == 204

    link = _create_share_link(share_client, conversation_id, "read", headers=owner).json()
    assert _replay(share_client, conversation_id, headers=bob).status_code == 200
    assert _revoke_share_link(share_client, conversation_id, link["token"], headers=owner).status_code == 204
    assert _replay(share_client, conversation_id, headers=bob).status_code == 404


# --- HTTP: managing existing access --------------------------------------------------------------


def test_owner_can_change_a_grantees_permission(share_client, db_conn, tenant):
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    _grant(db_conn, tenant)
    assert (
        _set_share_permission(share_client, "c1", "bob", "write", headers=_bearer("alice", tenant)).status_code == 204
    )
    assert _replay(share_client, "c1", headers=_bearer("bob", tenant)).json()["permission"] == "write"

    # A non-owner, and a grantee who doesn't exist, both read as 404.
    assert (
        _set_share_permission(share_client, "c1", "bob", "read", headers=_bearer("mallory", tenant)).status_code == 404
    )
    assert (
        _set_share_permission(share_client, "c1", "nobody", "read", headers=_bearer("alice", tenant)).status_code == 404
    )


def test_owner_can_cancel_a_pending_invite(share_client, db_conn, tenant):
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    _invite(share_client, "c1", {"email": "new@acme.com"}, headers=_bearer("alice", tenant))
    assert (
        _cancel_pending_share(share_client, "c1", "new@acme.com", headers=_bearer("alice", tenant)).status_code == 204
    )
    listing = _list_shares(share_client, "c1", headers=_bearer("alice", tenant)).json()
    assert listing["pending"] == []
    # Idempotent, and a non-owner's attempt is a silent no-op that reveals nothing.
    assert (
        _cancel_pending_share(share_client, "c1", "new@acme.com", headers=_bearer("mallory", tenant)).status_code == 204
    )


def test_shares_listing_shows_grantees_pending_and_the_link(share_client, db_conn, tenant):
    bob = _seed_user(db_conn, "bob@acme.com", tenant)
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    _invite(
        share_client,
        "c1",
        {"email": "bob@acme.com", "permission": "write"},
        headers=_bearer("alice", tenant),
    )
    _invite(share_client, "c1", {"email": "new@acme.com"}, headers=_bearer("alice", tenant))
    _create_share_link(share_client, "c1", "read", headers=_bearer("alice", tenant))

    listing = _list_shares(share_client, "c1", headers=_bearer("alice", tenant)).json()
    assert [s["grantee_user_id"] for s in listing["shares"]] == [bob]
    assert listing["shares"][0]["email"] == "bob@acme.com"
    assert listing["shares"][0]["permission"] == "write"
    assert [p["email"] for p in listing["pending"]] == ["new@acme.com"]
    assert listing["link"]["permission"] == "read" and listing["link"]["token"]


def test_revoking_a_grant_locks_the_grantee_out(share_client, db_conn, tenant):
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    _grant(db_conn, tenant)
    assert _replay(share_client, "c1", headers=_bearer("bob", tenant)).status_code == 200
    assert _revoke_share(share_client, "c1", "bob", headers=_bearer("alice", tenant)).status_code == 204
    assert _replay(share_client, "c1", headers=_bearer("bob", tenant)).status_code == 404


# --- HTTP: the org link --------------------------------------------------------------------------


def test_org_link_grants_the_whole_tenant_without_any_redemption(share_client, tenant):
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    token = _create_share_link(share_client, "c1", "read", headers=_bearer("alice", tenant)).json()["token"]

    for user in ("bob", "carol"):
        # Resolving the URL's token only says *what* to open; the read itself is what admits them.
        resolved = share_client.get(f"/api/share-links/{token}", headers=_bearer(user, tenant))
        assert resolved.status_code == 200 and resolved.json()["conversation_id"] == "c1"
        got = _replay(share_client, "c1", headers=_bearer(user, tenant))
        assert got.status_code == 200 and got.json()["permission"] == "read"

    # Nobody accrued a grant row — the link is the only thing holding this open.
    listing = _list_shares(share_client, "c1", headers=_bearer("alice", tenant)).json()
    assert listing["shares"] == []


def test_revoking_the_org_link_locks_everyone_out_at_once(share_client, tenant):
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    token = _create_share_link(share_client, "c1", "read", headers=_bearer("alice", tenant)).json()["token"]
    assert _replay(share_client, "c1", headers=_bearer("bob", tenant)).status_code == 200

    assert _revoke_share_link(share_client, "c1", token, headers=_bearer("alice", tenant)).status_code == 204
    assert _replay(share_client, "c1", headers=_bearer("bob", tenant)).status_code == 404
    assert share_client.get(f"/api/share-links/{token}", headers=_bearer("bob", tenant)).status_code == 404


def test_org_link_does_not_cross_tenants(share_client, tenant, tenant2):
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    token = _create_share_link(share_client, "c1", "read", headers=_bearer("alice", tenant)).json()["token"]
    assert share_client.get(f"/api/share-links/{token}", headers=_bearer("outsider", tenant2)).status_code == 404
    assert _replay(share_client, "c1", headers=_bearer("outsider", tenant2)).status_code == 404


def test_resolving_an_unknown_token_404s(share_client, tenant):
    assert share_client.get("/api/share-links/does-not-exist", headers=_bearer("bob", tenant)).status_code == 404


# --- HTTP: what write access does, and does not, grant -------------------------------------------


def test_write_grantee_can_continue_the_shared_conversation(share_client, db_conn, tenant):
    """The whole point of a write share: bob's turn appends to alice's conversation, not to a copy."""
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    _grant(db_conn, tenant, permission=Permission.WRITE)
    before = _events_count(db_conn, tenant)

    response = share_client.post("/agui", json=_run("c1", "my turn"), headers=_bearer("bob", tenant))
    assert "RUN_ERROR" not in _sse_types(response.text)
    assert "RUN_FINISHED" in _sse_types(response.text)
    assert _events_count(db_conn, tenant) > before

    # Both turns are in the one shared transcript, which is what the owner now sees too.
    replay = _replay(share_client, "c1", headers=_bearer("alice", tenant)).json()
    assert [t["user"]["content"] for t in replay["turns"]] == ["hello", "my turn"]


def test_a_write_grantees_turn_records_who_wrote_it(share_client, db_conn, tenant):
    """With more than one author, an unattributed transcript would credit every turn to whoever is
    reading. The owner's own turns stay unattributed — absent means "the owner"."""
    bob = _seed_user(db_conn, "bob@acme.com", tenant, name="Bob Chen")
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice@acme.com", tenant))
    _grant(db_conn, tenant, grantee=bob, owner="alice@acme.com", permission=Permission.WRITE)
    share_client.post("/agui", json=_run("c1", "my turn"), headers=_bearer(bob, tenant))

    turns = _replay(share_client, "c1", headers=_bearer("alice@acme.com", tenant)).json()["turns"]
    assert "author_user_id" not in turns[0]["user"]
    assert turns[1]["user"]["author_user_id"] == bob
    assert turns[1]["user"]["author_name"] == "Bob Chen"


def test_a_write_grantees_spend_is_billed_to_them_not_the_owner(share_client, db_conn, tenant):
    """The billing half of attribution. Unlike the transcript author — which is
    omitted for the owner, since absent means "the owner" there — every serve turn records its
    writer, so "cost by actor" is a plain grouping that survives the conversation being erased
    out from under it."""
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    _grant(db_conn, tenant, permission=Permission.WRITE)
    share_client.post("/agui", json=_run("c1", "my turn"), headers=_bearer("bob", tenant))

    with db_conn.read() as view:
        turn_rows = view.prefix(TURNS, tenant, "c1")
        assert [(key[2], row.get("actor_user_id")) for key, row in turn_rows] == [(0, "alice"), (1, "bob")]
        # Ownership is untouched by who wrote a turn — that separation is the point.
        assert view.get(CONVERSATIONS, (tenant, "c1"))["user_id"] == "alice"


def test_cost_by_actor_attributes_spend_per_writer_without_duplicating_any_of_it(share_client, db_conn, tenant):
    """``cost_by_actor`` resolves a call's actor from the FIRST ``turns`` row of its turn_index (the
    old view's correlated scalar subquery) rather than a join, precisely so it cannot fan out. A join
    matching two ``turns`` rows for one turn_index would silently double every reported dollar — the
    worst possible failure in a cost report — so pin both that the split is right and that the totals
    are exactly what ``llm_calls`` holds."""
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    _grant(db_conn, tenant, permission=Permission.WRITE)
    share_client.post("/agui", json=_run("c1", "my turn"), headers=_bearer("bob", tenant))

    # The stub adapter reports no per-call usage, so seed one priced call per turn — the cost grain
    # is llm_calls, and without rows there the fan-out guard below would pass vacuously.
    with db_conn.write_sync("core") as txn:
        for turn_index, tokens in ((0, 100), (1, 300)):
            txn.put(
                LLM_CALLS,
                (tenant, "c1", turn_index, 0),
                {
                    "sdk": "stub",
                    "provider": "openai",
                    "model": "gpt-4o-mini",
                    "input_tokens": tokens,
                    "output_tokens": 0,
                    "created_at": now_utc(),
                    "cost_usd": tokens * 0.15 / 1e6,
                },
            )

    split = {row["actor_user_id"]: row for row in aggregate.cost_by_actor(db_conn, tenant)}
    assert set(split) == {"alice", "bob"}
    assert split["alice"]["input_tokens"] == 100
    assert split["bob"]["input_tokens"] == 300  # the grantee's spend is the grantee's, not the owner's
    assert split["bob"]["cost_usd"] > split["alice"]["cost_usd"] > 0  # the stamped cost, per writer

    with db_conn.read() as view:
        calls = view.prefix(LLM_CALLS, tenant)
    base = (len(calls), sum(row.get("input_tokens", 0) for _, row in calls))
    priced = (sum(r["calls"] for r in split.values()), sum(r["input_tokens"] for r in split.values()))
    assert priced == base == (2, 400)


def test_a_grant_revoked_during_the_run_stops_the_turn_landing(share_client, db_conn, tenant):
    """The write gate runs at stream START and the turn persists minutes later, so without a re-check
    under the turn lock an owner who revokes mid-stream still gets the message — one the writer can no
    longer even see. `_persist_turn` re-asks `effective_permission` inside `store.turn()` and drops
    the turn instead."""
    from ag_ui.core import RunAgentInput
    from rb2.core.adapter import TurnContext
    from rb2.core.runtime import _persist_turn
    from rb2.serve.identity import Principal
    from rb2.shares.access import SharesAccess
    from rb2.shares.options import SharingOptions

    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    _grant(db_conn, tenant, permission=Permission.WRITE)

    def _persist_as_bob(run_id: str) -> int | None:
        """One turn of bob's, at the state an in-flight run ends in.

        ``access`` is passed explicitly and is the whole point: `_persist_turn` falls back to
        `OwnerOnlyAccess` when it is omitted, under which bob — never the owner — is refused
        whatever the share rows say. A call without it asserts nothing about revocation.
        """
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
            db_conn,
            "stub",
            run_id,
            ctx,
            [{"type": "TEXT_MESSAGE_CONTENT"}],
            {"input_tokens": 1},
            "hi",
            "active",
            access=SharesAccess(SharingOptions(allow_reply_grants=True)),
        )

    # The positive control, and it is load-bearing: it pins that this exact call *does* land while
    # the grant stands, so the assertions below can only be explained by the revocation.
    before = _events_count(db_conn, tenant)
    assert _persist_as_bob("r0") is not None
    landed = _events_count(db_conn, tenant)
    assert landed > before

    _store(db_conn).delete_share(tenant, "c1", "bob", "alice")

    from rb2.history.stores.base import ConversationOwnershipError

    # A drop is an exception now, not a sentinel (ADR 0056): the caller has to distinguish
    # "dropped" from "committed" to tell the writer, and `None` could not carry that.
    with pytest.raises(ConversationOwnershipError):
        _persist_as_bob("r1")
    assert _events_count(db_conn, tenant) == landed
    with db_conn.read() as view:  # and the revoked turn was not billed to him either
        actor_turns = [row for _, row in view.prefix(TURNS, tenant, "c1") if row.get("actor_user_id") == "bob"]
        assert len(actor_turns) == 1  # r0's, never r1's


# --- #240: telling the writer when a turn was refused or dropped ---------------------------------


class _RevokesMidStreamAdapter:
    """Streams a complete, successful reply and revokes the writer's grant on the way through.

    The point is to reach ``_persist_turn``'s re-check the way production does — after ``RUN_FINISHED``
    is already on the wire — rather than by reconstructing the end-of-run state by hand. The revoke
    lands mid-stream, exactly like an owner clicking "remove access" while the agent is replying.
    """

    sdk = "stub"

    def __init__(self, db, tenant: str, conversation_id: str = "c1", grantee: str = "bob", owner: str = "alice"):
        self._db, self._tenant = db, tenant
        self._conversation_id, self._grantee, self._owner = conversation_id, grantee, owner

    def stream(self, ctx):
        return self._gen(ctx)

    async def _gen(self, ctx):
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        yield TextMessageStartEvent(message_id="m1", role="assistant")
        yield TextMessageContentEvent(message_id="m1", delta="a reply nobody will keep")
        yield TextMessageEndEvent(message_id="m1")
        # Only the grantee's own turn revokes; the owner's seeding turn must stream untouched.
        if ctx.principal is not None and ctx.principal.user_id == self._grantee:
            ConversationShareStore(self._db).delete_share(
                self._tenant, self._conversation_id, self._grantee, self._owner
            )
        ctx.memory_outcome = AppCut(full=b"[]", stamp=_STUB_STAMP)
        ctx.usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
        ctx.provider, ctx.model = "stub", "stub-1"
        yield RunFinishedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)


class _ErasesMidStreamAdapter:
    """Streams a complete reply and erases the conversation on the way through.

    The erase half of the drop (ADR 0041's gravestone) reaches ``_persist_turn`` through the same
    ``except`` as the revoke half, but only via ``store.turn()`` rather than the in-transaction
    re-check — a different raise site, on the wire for the first time here. Erases only the turn
    that asks for it by text, so the seeding turn can create the conversation first.
    """

    sdk = "stub"
    ERASE_ME = "erase me"

    def __init__(self, db, tenant: str, conversation_id: str = "c1"):
        self._db, self._tenant, self._conversation_id = db, tenant, conversation_id

    def stream(self, ctx):
        return self._gen(ctx)

    async def _gen(self, ctx):
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        yield TextMessageStartEvent(message_id="m1", role="assistant")
        yield TextMessageContentEvent(message_id="m1", delta="a reply nobody will keep")
        yield TextMessageEndEvent(message_id="m1")
        messages = ctx.run_input.messages
        if messages and getattr(messages[-1], "content", None) == self.ERASE_ME:
            # The real thing, not a hand-set status: the gravestone the persist must refuse to
            # resurrect is written by this function and nowhere else.
            erase_conversation(self._db, self._tenant, self._conversation_id)
        ctx.memory_outcome = AppCut(full=b"[]", stamp=_STUB_STAMP)
        ctx.usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
        ctx.provider, ctx.model = "stub", "stub-1"
        yield RunFinishedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)


class _RevokesThenStallsAdapter:
    """Revokes the grantee's grant and then blocks forever, so the *test* decides when the consumer
    leaves rather than racing the adapter's own end of stream.

    The revoke lands **before** ``RUN_STARTED`` deliberately: the producer resumes the generator as
    soon as the queue accepts an event, so revoking afterwards would leave the consumer's first read
    racing the revoke. Anyone but the grantee gets an ordinary complete turn — the seeding turn has
    to create the conversation.
    """

    sdk = "stub"

    def __init__(self, db, tenant: str, conversation_id: str = "c1", grantee: str = "bob", owner: str = "alice"):
        self._db, self._tenant = db, tenant
        self._conversation_id, self._grantee, self._owner = conversation_id, grantee, owner

    def stream(self, ctx):
        return self._gen(ctx)

    async def _gen(self, ctx):
        stalling = ctx.principal is not None and ctx.principal.user_id == self._grantee
        if stalling:
            ConversationShareStore(self._db).delete_share(
                self._tenant, self._conversation_id, self._grantee, self._owner
            )
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        if stalling:
            await asyncio.Event().wait()  # never set: the only way out is the consumer's cancel
        yield TextMessageStartEvent(message_id="m1", role="assistant")
        yield TextMessageContentEvent(message_id="m1", delta="hi")
        yield TextMessageEndEvent(message_id="m1")
        ctx.memory_outcome = AppCut(full=b"[]", stamp=_STUB_STAMP)
        ctx.usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
        ctx.provider, ctx.model = "stub", "stub-1"
        yield RunFinishedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)


@pytest.fixture
def erasing_client(db_conn, tenant, monkeypatch):
    """``share_client``, but the stub adapter erases the conversation mid-stream on request."""
    monkeypatch.setenv("EMBED_SIGNING_SECRET", _EMBED_SECRET)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    app = build_fastapi_app(
        adapters={"stub": _ErasesMidStreamAdapter(db_conn, tenant)}, db=db_conn, extensions=_extensions()
    )
    with TestClient(app) as client:
        yield client


@pytest.fixture
def stalling_client(db_conn, tenant, monkeypatch):
    """``share_client``, but the grantee's turn revokes its own grant and then hangs."""
    monkeypatch.setenv("EMBED_SIGNING_SECRET", _EMBED_SECRET)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    app = build_fastapi_app(
        adapters={"stub": _RevokesThenStallsAdapter(db_conn, tenant)}, db=db_conn, extensions=_extensions()
    )
    with TestClient(app) as client:
        yield client


@pytest.fixture
def revoking_client(db_conn, tenant, monkeypatch):
    """``share_client``, but the stub adapter revokes the grantee's write access mid-stream."""
    monkeypatch.setenv("EMBED_SIGNING_SECRET", _EMBED_SECRET)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    app = build_fastapi_app(
        adapters={"stub": _RevokesMidStreamAdapter(db_conn, tenant)}, db=db_conn, extensions=_extensions()
    )
    with TestClient(app) as client:
        yield client


def test_a_revoked_grant_ends_the_stream_with_turn_not_saved(revoking_client, db_conn, tenant):
    """The drop is silent today: the adapter has already emitted RUN_FINISHED, so the browser sees a
    normal successful turn while the server stored nothing. It must end with a RUN_ERROR naming the
    turn as unsaved, *after* the RUN_FINISHED — RUN_FINISHED means the reply completed, not that the
    turn persisted."""
    revoking_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    _grant(db_conn, tenant, permission=Permission.WRITE)
    before = _events_count(db_conn, tenant)

    response = revoking_client.post("/agui", json=_run("c1", "my reply"), headers=_bearer("bob", tenant))

    types = _sse_types(response.text)
    assert types[-1] == "RUN_ERROR"
    assert types.index("RUN_FINISHED") < len(types) - 1  # the error supersedes the terminal status
    assert _sse_events(response.text)[-1]["code"] == "turn_not_saved"
    assert _events_count(db_conn, tenant) == before  # and nothing landed in the owner's log


def test_the_drop_notice_never_quotes_the_exception(revoking_client, db_conn, tenant):
    """Persist-path failures quote conversation ids and storage refs; the client gets a fixed
    literal (the rule at ``runtime.py:141-144``), never ``str(exc)``."""
    revoking_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    _grant(db_conn, tenant, permission=Permission.WRITE)

    response = revoking_client.post("/agui", json=_run("c1", "my reply"), headers=_bearer("bob", tenant))

    dropped = [e for e in _sse_events(response.text) if e.get("code") == "turn_not_saved"]
    assert dropped, "the drop must be on the wire before its wording can be checked"
    message = dropped[-1]["message"]
    assert "c1" not in message
    assert "ConversationOwnershipError" not in message
    assert "refusing to persist" not in message


def test_only_the_dropped_turn_is_told_it_was_not_saved(revoking_client, db_conn, tenant):
    """Both halves in one run against one fixture, because the negative alone pins nothing: before
    this change no turn could carry ``turn_not_saved`` at all, so "a committed turn does not" passed
    against the unfixed code and against any stub that emits nothing.

    The adapter revokes only for the grantee, so the owner's turn is the control: same client, same
    conversation, same adapter, and the only difference is whose grant was withdrawn mid-stream.
    """
    committed = revoking_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    assert not any(e.get("code") == "turn_not_saved" for e in _sse_events(committed.text))
    landed = _events_count(db_conn, tenant)
    assert landed > 0  # the control really did commit, rather than failing some other way

    _grant(db_conn, tenant, permission=Permission.WRITE)
    dropped = revoking_client.post("/agui", json=_run("c1", "my reply"), headers=_bearer("bob", tenant))
    assert any(e.get("code") == "turn_not_saved" for e in _sse_events(dropped.text))
    assert _events_count(db_conn, tenant) == landed  # and the dropped one added nothing


async def test_the_busy_refusal_names_its_code_on_the_wire(share_client, tenant):
    """First coverage of the ``ConversationBusy`` -> wire path. Driven through ``relay_turn`` rather
    than two racing POSTs: the gate is a plain in-process set claimed synchronously, so holding the
    claim is the whole precondition, and racing real requests would only add flake."""
    from rb2.serve.agui import relay_turn

    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    runtime = share_client.app.state.runtime
    principal = Principal(user_id="alice", tenant_key=tenant)
    payload = RunAgentInput(
        thread_id="c1", run_id="r1", messages=[], tools=[], context=[], state=None, forwarded_props={"agent": "stub"}
    )

    assert runtime.active_turns.try_acquire(tenant, "c1") is True  # someone else is mid-reply
    try:
        frames = [frame async for frame in relay_turn(runtime, payload, principal)]
    finally:
        runtime.active_turns.release(tenant, "c1")

    events = [
        json.loads(line[len("data: ") :])
        for frame in frames
        for line in frame.splitlines()
        if line.startswith("data: ")
    ]
    assert [e["type"] for e in events] == ["RUN_ERROR"]  # a refusal is one frame; no RUN_STARTED
    assert events[0]["code"] == "conversation_busy"


async def test_a_second_turn_on_a_fresh_thread_id_is_refused_too(share_client, tenant):
    """The gate is keyed on the id, not on the row (``runtime.py:483-496``), so a double-submit
    carrying the same *brand-new* thread id serialises exactly like an existing conversation."""
    from rb2.serve.agui import relay_turn

    runtime = share_client.app.state.runtime
    principal = Principal(user_id="alice", tenant_key=tenant)
    payload = RunAgentInput(
        thread_id="brand-new",
        run_id="r1",
        messages=[],
        tools=[],
        context=[],
        state=None,
        forwarded_props={"agent": "stub"},
    )

    assert runtime.active_turns.try_acquire(tenant, "brand-new") is True
    try:
        frames = [frame async for frame in relay_turn(runtime, payload, principal)]
    finally:
        runtime.active_turns.release(tenant, "brand-new")

    events = [
        json.loads(line[len("data: ") :])
        for frame in frames
        for line in frame.splitlines()
        if line.startswith("data: ")
    ]
    assert [e["code"] for e in events] == ["conversation_busy"]


def test_a_revoked_drop_names_a_different_cause_than_an_erased_one(share_client, db_conn, tenant, caplog):
    """The mirror of the erase-path assertion in ``test_history_erasure.py``: without both, a
    hardcoded ``cause`` literal would satisfy either one on its own. Two causes, one neutral wire
    code — that split is the whole reason the neutral code is affordable (ADR 0056)."""
    from rb2.core.runtime import _persist_turn
    from rb2.history.stores.base import ConversationOwnershipError
    from rb2.serve.identity import Principal

    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    _grant(db_conn, tenant, permission=Permission.WRITE)
    ctx = TurnContext(
        tenant_id=tenant,
        conversation_id="c1",
        run_input=RunAgentInput(
            thread_id="c1", run_id="r1", messages=[], tools=[], context=[], state=None, forwarded_props={}
        ),
        principal=Principal(user_id="bob", tenant_key=tenant),
        owner_user_id="alice",
    )
    _store(db_conn).delete_share(tenant, "c1", "bob", "alice")

    with caplog.at_level("INFO"), pytest.raises(ConversationOwnershipError):
        _persist_turn(
            db_conn, "stub", "r1", ctx, [{"type": "TEXT_MESSAGE_CONTENT"}], {"input_tokens": 1}, "hi", "active", None
        )

    assert "cause=ConversationOwnershipError" in caplog.text


def test_a_still_valid_grant_persists_normally(share_client, db_conn, tenant):
    """The mirror of the test above: the re-check must not become a way to drop legitimate turns."""
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    _grant(db_conn, tenant, permission=Permission.WRITE)
    before = _events_count(db_conn, tenant)

    response = share_client.post("/agui", json=_run("c1", "still allowed"), headers=_bearer("bob", tenant))
    assert "RUN_ERROR" not in _sse_types(response.text)
    assert _events_count(db_conn, tenant) > before


def test_a_real_post_is_refused_while_the_conversation_is_claimed(share_client, db_conn, tenant):
    """The route wiring *above* ``relay_turn``. The two tests that drive the generator directly say
    nothing about how ``/agui`` builds and streams it, so a regression in the route — the payload
    parse, the principal dependency, the StreamingResponse — would leave them both green. Driven
    with the gate held rather than by racing two POSTs: the claim is a synchronous in-process set,
    so holding it *is* the precondition, and a real race would only add flake.
    """
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    runtime = share_client.app.state.runtime
    before = _events_count(db_conn, tenant)

    assert runtime.active_turns.try_acquire(tenant, "c1") is True  # someone else is mid-reply
    try:
        response = share_client.post("/agui", json=_run("c1", "second writer"), headers=_bearer("alice", tenant))
    finally:
        runtime.active_turns.release(tenant, "c1")

    assert response.status_code == 200  # a refusal is a normal SSE stream, never an HTTP error
    assert _sse_types(response.text) == ["RUN_ERROR"]  # one frame; no RUN_STARTED
    assert _sse_events(response.text)[0]["code"] == "conversation_busy"
    assert _events_count(db_conn, tenant) == before  # and the refused turn stored nothing


def test_an_erase_mid_run_ends_the_stream_with_turn_not_saved(erasing_client, db_conn, tenant):
    """The erase half of the drop, end to end. Its raise site differs from the revoke's — the
    gravestone check inside ``store.turn()``, not the in-transaction permission re-check — and only
    the revoke half had reached the wire in a test. One neutral code covers both (ADR 0056), so this
    also pins that the erase does *not* leak a second, more specific code.
    """
    erasing_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    before = _events_count(db_conn, tenant)

    response = erasing_client.post(
        "/agui", json=_run("c1", _ErasesMidStreamAdapter.ERASE_ME), headers=_bearer("alice", tenant)
    )

    types = _sse_types(response.text)
    assert types[-1] == "RUN_ERROR"
    assert types.index("RUN_FINISHED") < len(types) - 1  # the error supersedes the terminal status
    last = _sse_events(response.text)[-1]
    assert last["code"] == "turn_not_saved"  # the same neutral code the revoke half sends
    assert "erased" not in last["message"] and "deleted" not in last["message"]
    assert _events_count(db_conn, tenant) == 0  # the erase took the seeded turn; the new one never landed
    assert before > 0  # and the seeding turn really had landed, so the count above means something


async def test_a_writer_who_left_is_told_nothing(stalling_client, db_conn, tenant, caplog):
    """ADR 0056's last consequence, in CI rather than in prose: nothing is emitted when the consumer
    has already disconnected, and the turn is dropped exactly as before.

    The drop must be *proved*, not assumed — a test that only asserts the absence of a frame passes
    against a build where no drop happened at all. The ``cause=`` log line is that proof.
    """
    from rb2.web import WEB_CHANNEL_ID

    stalling_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    _grant(db_conn, tenant, permission=Permission.WRITE)
    before = _events_count(db_conn, tenant)

    runtime = stalling_client.app.state.runtime
    payload = RunAgentInput(
        thread_id="c1",
        run_id="r1",
        messages=[{"id": "u1", "role": "user", "content": "my reply"}],
        tools=[],
        context=[],
        state=None,
        forwarded_props={"agent": "stub"},
    )

    with caplog.at_level("INFO"):
        handle = await runtime.run_turn(Principal(user_id="bob", tenant_key=tenant), payload, channel=WEB_CHANNEL_ID)
        events = [await handle.__anext__()]  # RUN_STARTED — the grant is already gone by now
        handle.cancel()  # the browser tab closes mid-reply
        async for event in handle:
            events.append(event)

    assert "cause=ConversationOwnershipError" in caplog.text  # the turn really was dropped
    assert not any(getattr(event, "code", None) == "turn_not_saved" for event in events)
    assert _events_count(db_conn, tenant) == before  # and it landed nothing, exactly as before


def test_read_grantee_cannot_continue_the_shared_conversation(share_client, db_conn, tenant):
    """Read-only means the composer path is closed: a grantee POSTing to /agui with the shared
    thread id must get a refusal (RUN_ERROR), and nothing may be appended to the owner's log."""
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    _grant(db_conn, tenant)
    before = _events_count(db_conn, tenant)

    response = share_client.post("/agui", json=_run("c1", "let me in"), headers=_bearer("bob", tenant))
    assert "RUN_ERROR" in _sse_types(response.text)
    assert _events_count(db_conn, tenant) == before  # the owner's log is untouched


def test_a_read_only_org_link_does_not_open_the_write_path(share_client, tenant):
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    _create_share_link(share_client, "c1", "read", headers=_bearer("alice", tenant))
    response = share_client.post("/agui", json=_run("c1", "let me in"), headers=_bearer("bob", tenant))
    assert "RUN_ERROR" in _sse_types(response.text)


def test_a_write_org_link_opens_the_write_path(share_client, tenant):
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    _create_share_link(share_client, "c1", "write", headers=_bearer("alice", tenant))
    response = share_client.post("/agui", json=_run("c1", "my turn"), headers=_bearer("bob", tenant))
    assert "RUN_ERROR" not in _sse_types(response.text)


def test_a_stranger_still_cannot_hijack_a_thread_id(share_client, tenant):
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    response = share_client.post("/agui", json=_run("c1", "mine now"), headers=_bearer("mallory", tenant))
    errors = [e for e in _sse_events(response.text) if e.get("type") == "RUN_ERROR"]
    assert errors and errors[0]["code"] == "not_found"


def test_write_grantee_still_cannot_rename_or_delete_the_shared_conversation(share_client, db_conn, tenant):
    """Write means "converse", not "administer" — the owner-only surfaces stay owner-only even for
    someone who may reply."""
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    _grant(db_conn, tenant, permission=Permission.WRITE)

    assert _rename(share_client, "c1", "hijacked", headers=_bearer("bob", tenant)).status_code == 404
    assert _delete(share_client, "c1", headers=_bearer("bob", tenant)).status_code == 404
    assert _replay(share_client, "c1", headers=_bearer("alice", tenant)).status_code == 200


def test_write_grantee_still_cannot_manage_sharing(share_client, db_conn, tenant):
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    _grant(db_conn, tenant, permission=Permission.WRITE)
    bob = _bearer("bob", tenant)

    assert _list_shares(share_client, "c1", headers=bob).status_code == 404
    assert _invite(share_client, "c1", {"email": "x@acme.com"}, headers=bob).status_code == 404
    assert _create_share_link(share_client, "c1", "write", headers=bob).status_code == 404
    # Nor may they re-permission or revoke an existing grant — including their own. "Write" is
    # permission to converse, never to administer (ADR 0017), and these two verbs are the ones that
    # would let a grantee quietly promote themselves or lock the owner's other invitees out.
    assert _set_share_permission(share_client, "c1", "bob", "write", headers=bob).status_code == 404
    # Revoking is deliberately idempotent — a non-owner gets 204 rather than a 404 that would
    # reveal whether a grant exists. So the assertion is the effect, not the status: bob's own
    # grant survives his attempt to delete it, and he still reaches the conversation.
    assert _revoke_share(share_client, "c1", "bob", headers=bob).status_code == 204
    assert _replay(share_client, "c1", headers=bob).status_code == 200


def test_write_grantee_still_cannot_rate_or_clear_ratings(share_client, db_conn, tenant):
    from rb2.feedback.store import FEEDBACK

    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    _grant(db_conn, tenant, permission=Permission.WRITE)
    # The owner rates their reply; the grantee then tries to rate and to un-rate.
    rated = share_client.post(
        "/api/feedback",
        json={"conversation_id": "c1", "message_id": "m1", "rating": "up"},
        headers=_bearer("alice", tenant),
    )
    assert rated.status_code == 200

    assert (
        share_client.post(
            "/api/feedback",
            json={"conversation_id": "c1", "message_id": "m1", "rating": "down"},
            headers=_bearer("bob", tenant),
        ).status_code
        == 404
    )
    # Un-rating is idempotent-204 by contract, but it must not touch the owner's rating.
    share_client.delete("/api/feedback?conversation_id=c1&message_id=m1", headers=_bearer("bob", tenant))
    with db_conn.read() as view:
        ratings = [row["rating"] for _, row in view.prefix(FEEDBACK, tenant, "c1")]
    assert ratings == ["up"]  # alice's thumb survived bob's attempts


# --- HTTP: the unseen badge ----------------------------------------------------------------------


def test_a_new_share_is_badged_until_the_recipient_opens_it(share_client, db_conn, tenant):
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    _grant(db_conn, tenant)

    row = share_client.get("/api/conversations", headers=_bearer("bob", tenant)).json()["conversations"][0]
    assert row["unseen"] is True

    _replay(share_client, "c1", headers=_bearer("bob", tenant))
    row = share_client.get("/api/conversations", headers=_bearer("bob", tenant)).json()["conversations"][0]
    assert row["unseen"] is False


def test_the_owner_sees_themselves_and_when_each_recipient_first_opened_it(share_client, db_conn, tenant):
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    _grant(db_conn, tenant)
    listing = lambda: share_client.get(  # noqa: E731
        "/api/conversations/shares", params={"conversation_id": "c1"}, headers=_bearer("alice", tenant)
    ).json()

    assert listing()["owner"]["user_id"] == "alice"
    assert listing()["shares"][0]["opened_at"] is None
    row = share_client.get("/api/conversations", headers=_bearer("bob", tenant)).json()["conversations"][0]
    assert row["shared_at"] is not None

    replay = _replay(share_client, "c1", headers=_bearer("bob", tenant)).json()
    assert replay["shared_by"] == "alice" and replay["shared_at"] is not None
    assert listing()["shares"][0]["opened_at"] is not None


def test_an_org_linked_conversation_does_not_appear_in_another_members_sidebar(share_client, tenant):
    """An org-wide door is a standing affordance, not something addressed to anyone. Listing it
    would put the conversation in every tenant member's sidebar the moment any link is minted —
    including people who were never given the URL. Bob reaches it by following the link, not by
    finding it (ADR 0017)."""
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    _create_share_link(share_client, "c1", "read", headers=_bearer("alice", tenant))
    rows = share_client.get("/api/conversations", headers=_bearer("bob", tenant)).json()["conversations"]
    assert rows == []

    # ...but the link itself still opens it for him.
    assert _replay(share_client, "c1", headers=_bearer("bob", tenant)).status_code == 200


# --- HTTP: blobs, erasure, display names ---------------------------------------------------------


def test_recipient_can_download_a_shared_conversations_blob(share_client, db_conn, tenant):
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    ref = RecordBlobStore(db_conn).put(b"shared artifact", "text/plain", tenant_id=tenant)
    with db_conn.write_sync("core") as txn:
        record_blob_refs(txn, tenant, "c1", [ref], link=True)
    blob_id = ref.removeprefix("blob://")

    # A stranger can't; the recipient can once granted.
    assert share_client.get(f"/blobs/{blob_id}", headers=_bearer("bob", tenant)).status_code == 404
    _grant(db_conn, tenant)
    got = share_client.get(f"/blobs/{blob_id}", headers=_bearer("bob", tenant))
    assert got.status_code == 200 and got.content == b"shared artifact"


def test_erasing_a_conversation_drops_its_shares_links_and_pending_invites(share_client, db_conn, tenant):
    share_client.post("/agui", json=_run("c1"), headers=_bearer("alice", tenant))
    store = _store(db_conn)
    store.create_share(tenant, "c1", "bob", granted_by="alice")
    link = store.upsert_org_link(tenant, "c1", created_by="alice", permission=Permission.READ)
    store.upsert_pending_share(tenant, "c1", "new@acme.com", "alice", Permission.READ)

    assert _delete(share_client, "c1", headers=_bearer("alice", tenant)).status_code == 204
    with db_conn.read() as view:
        assert view.prefix(CONVERSATION_SHARES, tenant, "c1") == []
        assert view.prefix(PENDING_SHARES, tenant, "c1") == []
        assert view.prefix(SHARE_LINKS_BY_CONV, tenant, "c1") == []
        assert view.get(SHARE_LINK_LIVE, (tenant, "c1")) is None
        # The token row itself is gone too — not merely unindexed, or the capability would live on.
        assert view.get(SHARE_LINKS, (link["token"],)) is None


def test_shared_by_shows_the_sharers_display_name(share_client, db_conn, tenant):
    """The grantee's sidebar says who shared it in human terms — the directory name (or email), never
    the raw user id, which falls back only for sharers the directory has never seen."""
    alice = _seed_user(db_conn, "alice@acme.com", tenant, name="Alice Kowalska")
    bob = _seed_user(db_conn, "bob@acme.com", tenant)
    share_client.post("/agui", json=_run("c1"), headers=_bearer(alice, tenant))
    _invite(share_client, "c1", {"email": "bob@acme.com"}, headers=_bearer(alice, tenant))

    bob_list = share_client.get("/api/conversations", headers=_bearer(bob, tenant)).json()["conversations"]
    assert bob_list[0]["shared_by"] == "Alice Kowalska"


# --- HTTP with a verified email: the claim-on-sign-in flow ---------------------------------------


def test_a_pending_share_lands_the_first_time_the_invitee_signs_in(email_client, db_conn, tenant):
    """End to end, the flow the reshape exists for: alice invites an address nobody has signed in
    with, nothing is mailed, and the conversation is simply *there* when that person arrives."""
    client, as_user = email_client
    client.post("/agui", json=_run("c1"))
    invited = _invite(client, "c1", {"email": "new@acme.com", "permission": "write"}).json()
    assert invited["status"] == "pending"

    as_user("google_new", email="new@acme.com")
    rows = client.get("/api/conversations").json()["conversations"]
    assert [r["conversation_id"] for r in rows] == ["c1"]
    assert rows[0]["owned"] is False and rows[0]["permission"] == "write" and rows[0]["unseen"] is True

    # And the pending row is consumed, so the owner's panel no longer shows them as waiting.
    as_user("alice", email="alice@acme.com")
    assert _list_shares(client, "c1").json()["pending"] == []


def test_a_deep_link_claims_a_pending_share_before_the_list_ever_loads(email_client, tenant):
    """Opening a conversation directly must work on first click — the claim runs on the single-
    conversation read too, not only on the sidebar refresh."""
    client, as_user = email_client
    client.post("/agui", json=_run("c1"))
    _invite(client, "c1", {"email": "new@acme.com"})

    as_user("google_new", email="new@acme.com")
    got = _replay(client, "c1")
    assert got.status_code == 200 and got.json()["permission"] == "read"


def test_an_unverified_email_never_claims_a_pending_share(email_client, tenant):
    """The one check standing between "invite by email" and "claim anyone's invite": an address the
    principal has not proven must not widen access, however it was asserted."""
    client, as_user = email_client
    client.post("/agui", json=_run("c1"))
    _invite(client, "c1", {"email": "new@acme.com"})

    as_user("impostor", email="new@acme.com", verified=False)
    assert client.get("/api/conversations").json()["conversations"] == []
    assert _replay(client, "c1").status_code == 404

    # The pending share is still intact for its real recipient.
    as_user("google_new", email="new@acme.com", verified=True)
    assert _replay(client, "c1").status_code == 200


@pytest.fixture(autouse=True)
def launcher_application_identity(application_launcher):
    return application_launcher
