"""redb store for conversation sharing. This extension owns the ``shares/*`` tables; core never
touches them — conversation erasure reaches them only through the extension's ``on_erase`` seam
(see ``__init__.extension``).

Three ways a conversation reaches someone who does not own it, one table family each:

* ``shares/conversation_shares`` (+ the ``shares_by_grantee`` index) — a per-person grant, carrying
  ``read`` or ``write``.
* ``shares/share_links`` (+ ``share_links_by_conv`` and the ``share_link_live`` pointer) — the
  conversation's *org link*. The live row **is** the grant for every member of its tenant; there is
  no redemption step and no per-redeemer row, so revoking it withdraws everyone's link-derived
  access at once.
* ``shares/pending_shares`` (+ the ``pending_shares_by_email`` index) — a grant addressed to an
  email with no account yet, converted on that address's first verified sign-in.

``share_links`` is the one table **not** keyed by tenant: the token is a global capability handle,
and ``resolve_link`` checks the row's tenant before answering. Every sweep therefore has to reach
it through ``share_links_by_conv`` rather than by a tenant prefix.
"""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta

# Share-specific, but still core's: `tests/test_history_config.py` pins it to
# `rb2.core.config`, so moving the knob here is a separate change (ADR 0059 follow-up).
from rb2.core.config import pending_share_ttl_days
from rb2.core.store import Permission, highest, parse_permission
from rb2.history.tables import BLOB_REFS, CONVERSATION_BLOBS, CONVERSATIONS, now_utc
from rb2.db import Context, Database, ModuleHandle, ReadView, Schema, WriteView

#: The extension id — durable, spelled once (ADR 0020): the entry point, ``Extension.id``
#: and the storage module handle all read it.
EXTENSION_ID = "shares"
SHARES_MODULE = ModuleHandle(EXTENSION_ID)

#: Org-link token entropy, matching session ids / OAuth states.
_SHARE_TOKEN_BYTES = 32

# -> {permission, granted_by, seen_at, created_at}
CONVERSATION_SHARES = SHARES_MODULE.table("conversation_shares", key=("tenant", "conversation_id", "grantee_user_id"))
# (index) -> {} — the "shared with me" scan. Maintained ONLY by ConversationShareStore.
SHARES_BY_GRANTEE = SHARES_MODULE.table(
    "shares_by_grantee", key=("tenant", "grantee_user_id", "conversation_id"), replicate=False
)

# -> {tenant_id, conversation_id, created_by, permission, revoked_at, created_at}
# The one table NOT keyed by tenant: the token is a global capability handle; resolve_link checks
# the row's tenant before answering.
SHARE_LINKS = SHARES_MODULE.table("share_links", key=("token",))
# (index) -> {} — all links ever minted for a conversation.
SHARE_LINKS_BY_CONV = SHARES_MODULE.table(
    "share_links_by_conv", key=("tenant", "conversation_id", "token"), replicate=False
)
# (index) -> {token} — THE live link (structurally at most one), derived from share_links.
# Maintained ONLY by ConversationShareStore.
SHARE_LINK_LIVE = SHARES_MODULE.table("share_link_live", key=("tenant", "conversation_id"), replicate=False)

# -> {permission, granted_by, expires_at, created_at}
PENDING_SHARES = SHARES_MODULE.table("pending_shares", key=("tenant", "conversation_id", "email"))
# (index) -> {} — the claim-by-email scan.
PENDING_SHARES_BY_EMAIL = SHARES_MODULE.table(
    "pending_shares_by_email", key=("tenant", "email", "conversation_id"), replicate=False
)

SCHEMA = Schema(
    version=1,
    tables=[
        CONVERSATION_SHARES,
        SHARES_BY_GRANTEE,
        SHARE_LINKS,
        SHARE_LINKS_BY_CONV,
        SHARE_LINK_LIVE,
        PENDING_SHARES,
        PENDING_SHARES_BY_EMAIL,
    ],
)


def erase_conversation(view: WriteView, tenant_id: str, conversation_id: str) -> dict[str, int]:
    """The extension's ``on_erase`` hook: sharing dies with the conversation (ADR 0017).

    Core used to sweep these rows inline, and the reasoning it carried is unchanged: a share is
    **access control, not content**, so a TTL purge must not touch it and only an outright erasure
    revokes it. Without this sweep an erased id could still read as shared through a stale grant
    that runs before the gravestone check — or worse, resurrect as a grant when a pending share is
    claimed later.

    ``share_links`` is token-keyed, the one table not led by tenant, so its rows are reached
    through ``share_links_by_conv`` *before* that index is swept. A prefix delete by tenant would
    silently miss every org link.

    Runs inside core's erase transaction on a view scoped to this extension, so it commits (or
    aborts) atomically with the rest of the erase. Returns ``{table: rows}`` for the erase report.
    """
    counts: dict[str, int] = {}
    for key, _ in view.prefix(CONVERSATION_SHARES, tenant_id, conversation_id):
        view.delete(SHARES_BY_GRANTEE, (tenant_id, key[2], conversation_id))
    counts[CONVERSATION_SHARES.name] = view.delete_prefix(CONVERSATION_SHARES, tenant_id, conversation_id)

    links = 0
    for key, _ in view.prefix(SHARE_LINKS_BY_CONV, tenant_id, conversation_id):
        if view.delete(SHARE_LINKS, (key[2],)):
            links += 1
    counts[SHARE_LINKS.name] = links
    view.delete_prefix(SHARE_LINKS_BY_CONV, tenant_id, conversation_id)
    view.delete(SHARE_LINK_LIVE, (tenant_id, conversation_id))

    for key, _ in view.prefix(PENDING_SHARES, tenant_id, conversation_id):
        view.delete(PENDING_SHARES_BY_EMAIL, (tenant_id, key[2], conversation_id))
    counts[PENDING_SHARES.name] = view.delete_prefix(PENDING_SHARES, tenant_id, conversation_id)
    return counts


def erase_tenant(view: WriteView, tenant_id: str) -> dict[str, int]:
    """The extension's ``on_tenant_erase`` hook: every sharing row of one tenant.

    ``share_links`` is token-keyed — the one table not led by tenant — so its rows are reached
    through ``share_links_by_conv`` **before** that index is prefix-swept. A tenant-prefix delete
    alone would leave every org link behind, still resolvable by anyone holding the URL.
    """
    counts: dict[str, int] = {}
    links = 0
    for key, _ in view.prefix(SHARE_LINKS_BY_CONV, tenant_id):
        if view.delete(SHARE_LINKS, (key[2],)):
            links += 1
    counts[SHARE_LINKS.name] = links
    for table in (
        CONVERSATION_SHARES,
        SHARES_BY_GRANTEE,
        SHARE_LINKS_BY_CONV,
        SHARE_LINK_LIVE,
        PENDING_SHARES,
        PENDING_SHARES_BY_EMAIL,
    ):
        counts[table.name] = view.delete_prefix(table, tenant_id)
    return counts


class ConversationShareStore:
    """Conversation sharing.

    Three tables, three ways a conversation reaches someone who does not own it:

    * ``shares/conversation_shares`` — a per-person grant, carrying ``read`` or ``write``.
    * ``shares/share_links`` (+ ``share_link_live`` pointer) — the conversation's *org link*. The
      live row **is** the grant for every member of its tenant; there is no redemption step and
      no per-redeemer row, so revoking it withdraws everyone's link-derived access at once.
    * ``shares/pending_shares`` — a grant addressed to an email with no account yet, converted by
      :meth:`claim_pending_shares` on that address's first verified sign-in. The read path never
      converts it, but the access decision honours it via :meth:`pending_permission`.

    All of the sharing logic lives here, in one class, so two invariants are each stated once:
    only an owner may grant (:meth:`_owns` on a live, *owned* conversation row, never a
    client-supplied claim), and :meth:`effective_permission` is the only place the sources are
    combined. The read/write paths (``AguiStore`` + the conversation routes) only ever *ask*;
    they never write a grant.
    """

    def __init__(self, db: Database, *, org_links: bool = True) -> None:
        self.db = db
        self.org_links = org_links

    # --- grants (the rows the read path consults) -----------------------------------------------

    @staticmethod
    def _owns(view: ReadView, tenant_id: str, conversation_id: str, owner_user_id: str) -> bool:
        """Whether ``owner_user_id`` owns a live conversation — the gate on every mint/grant
        below. A None owner never passes: sharing is 503'd for an anonymous principal (there is no
        real owner to share as), so unlike the read predicates this never admits ownerless rows."""
        row = view.get(CONVERSATIONS, (tenant_id, conversation_id))
        return row is not None and row["status"] != "deleted" and row.get("user_id") == owner_user_id

    def _put_grant(self, txn: WriteView, tenant_id: str, conversation_id: str, grantee: str, row: dict) -> None:
        """THE single maintainer of ``conversation_shares`` + ``shares_by_grantee``."""
        txn.put(CONVERSATION_SHARES, (tenant_id, conversation_id, grantee), row)
        txn.put(SHARES_BY_GRANTEE, (tenant_id, grantee, conversation_id), {})

    def _delete_grant(self, txn: WriteView, tenant_id: str, conversation_id: str, grantee: str) -> None:
        txn.delete(CONVERSATION_SHARES, (tenant_id, conversation_id, grantee))
        txn.delete(SHARES_BY_GRANTEE, (tenant_id, grantee, conversation_id))

    def create_share(
        self,
        tenant_id: str,
        conversation_id: str,
        grantee_user_id: str,
        granted_by: str,
        permission: Permission = Permission.READ,
    ) -> bool:
        """Grant ``grantee_user_id`` access at ``permission``, on behalf of ``granted_by`` (the
        owner). Returns ``False`` when ``granted_by`` does not own a live conversation of that id
        — the route 404s, same as every other non-owner path. Idempotent, and re-inviting an
        existing grantee *updates* their permission (that is what "invite them again as an
        editor" means) while leaving ``created_at``/``seen_at`` alone, so a permission change
        does not re-badge the conversation as new. Ownership check and insert share one
        transaction so the conversation cannot be erased between them."""
        with self.db.write_sync(SHARES_MODULE.module_id, replicate=Context(tenant_id, conversation_id)) as txn:
            if not self._owns(txn, tenant_id, conversation_id, granted_by):
                return False
            existing = txn.get(CONVERSATION_SHARES, (tenant_id, conversation_id, grantee_user_id))
            if existing is not None:
                existing["permission"] = permission.value
                self._put_grant(txn, tenant_id, conversation_id, grantee_user_id, existing)
            else:
                self._put_grant(
                    txn,
                    tenant_id,
                    conversation_id,
                    grantee_user_id,
                    {
                        "permission": permission.value,
                        "granted_by": granted_by,
                        "seen_at": None,
                        "created_at": now_utc(),
                    },
                )
            return True

    def update_share_permission(
        self, tenant_id: str, conversation_id: str, grantee_user_id: str, owner_user_id: str, permission: Permission
    ) -> bool:
        """Flip an existing grantee between read and write, owner-scoped. Returns ``True`` if a
        grant was updated. Like :meth:`delete_share`, the ``granted_by`` match doubles as the
        owner check, so a non-owner's request hits nothing. Deliberately does *not* create a
        grant: changing the permission of someone who was never invited is a mistake, not an
        invite."""
        with self.db.write_sync(SHARES_MODULE.module_id, replicate=Context(tenant_id, conversation_id)) as txn:
            row = txn.get(CONVERSATION_SHARES, (tenant_id, conversation_id, grantee_user_id))
            if row is None or row.get("granted_by") != owner_user_id:
                return False
            row["permission"] = permission.value
            self._put_grant(txn, tenant_id, conversation_id, grantee_user_id, row)
            return True

    def mark_share_seen(self, tenant_id: str, conversation_id: str, grantee_user_id: str) -> None:
        """Stamp a grant as seen the first time its grantee opens the conversation — this is what
        clears the "new share" badge. Only ever set once (``seen_at is None`` guard), so it
        records *first* contact rather than last, and a no-op for the owner or a link-only
        reader, neither of whom has a grant row."""
        with self.db.write_sync(SHARES_MODULE.module_id, replicate=Context(tenant_id, conversation_id)) as txn:
            row = txn.get(CONVERSATION_SHARES, (tenant_id, conversation_id, grantee_user_id))
            if row is None or row.get("seen_at") is not None:
                return
            row["seen_at"] = now_utc()
            self._put_grant(txn, tenant_id, conversation_id, grantee_user_id, row)

    def delete_share(self, tenant_id: str, conversation_id: str, grantee_user_id: str, owner_user_id: str) -> bool:
        """Revoke a grantee's access, owner-scoped. Returns ``True`` if a grant was removed. Hard
        delete — the grantee's next request 404s; there is no revoked-but-visible state. The
        ``granted_by`` match doubles as the owner check, so a non-owner revoking hits nothing."""
        with self.db.write_sync(SHARES_MODULE.module_id, replicate=Context(tenant_id, conversation_id)) as txn:
            row = txn.get(CONVERSATION_SHARES, (tenant_id, conversation_id, grantee_user_id))
            if row is None or row.get("granted_by") != owner_user_id:
                return False
            self._delete_grant(txn, tenant_id, conversation_id, grantee_user_id)
            return True

    def leave_share(self, tenant_id: str, conversation_id: str, grantee_user_id: str) -> bool:
        """The recipient's side of a revoke: drop the grant *addressed to me*. Returns ``True`` if
        one was removed. Scoped by the grantee, never the owner — a person may always walk away
        from a conversation someone shared with them, and nobody else may walk away for them.
        Hard delete, like :meth:`delete_share`: the row is the recipient's reach, and there is no
        hidden-but-live state to resurrect. A live org link is untouched — that is the owner's
        standing door, not this person's grant — so a recipient who also holds the URL keeps
        link-derived access exactly as anyone in the tenant does."""
        with self.db.write_sync(SHARES_MODULE.module_id, replicate=Context(tenant_id, conversation_id)) as txn:
            if txn.get(CONVERSATION_SHARES, (tenant_id, conversation_id, grantee_user_id)) is None:
                return False
            self._delete_grant(txn, tenant_id, conversation_id, grantee_user_id)
            return True

    def _live_link(self, view: ReadView, tenant_id: str, conversation_id: str) -> tuple[str, dict] | None:
        """The conversation's live org link as ``(token, link_row)``, or ``None``."""
        if not self.org_links:
            return None
        pointer = view.get(SHARE_LINK_LIVE, (tenant_id, conversation_id))
        if pointer is None:
            return None
        token = pointer["token"]
        row = view.get(SHARE_LINKS, (token,))
        if row is None or row.get("revoked_at") is not None:
            return None
        return token, row

    def effective_permission(self, tenant_id: str, conversation_id: str, user_id: str, *, is_owner: bool) -> Permission:
        """What ``user_id`` may do with this conversation — **the** access decision.

        The highest of three sources wins: ownership (always ``WRITE``), a direct grant, and the
        conversation's live org link (which grants to every member of ``tenant_id``, so a caller
        who got this far by tenant scoping already qualifies). ``is_owner`` is passed in rather
        than re-queried because every caller has just loaded the conversation row to decide it;
        passing it keeps the *combination* in one place without a second lookup.

        Callers have already established the conversation exists and is not a gravestone
        (erasure sweeps the sharing tables), so this only asks about entitlement.
        """
        if is_owner:
            return Permission.WRITE
        best = Permission.NONE
        with self.db.read() as view:
            grant = view.get(CONVERSATION_SHARES, (tenant_id, conversation_id, user_id))
            if grant is not None:
                best = parse_permission(grant.get("permission"))
            live = self._live_link(view, tenant_id, conversation_id)
            if live is not None:
                best = highest(best, parse_permission(live[1].get("permission")))
        return best

    def list_shares(self, tenant_id: str, conversation_id: str, owner_user_id: str) -> list[dict]:
        """The owner's "who can see this" read: one row per grantee. Owner-scoped — returns
        nothing for a conversation the caller doesn't own, so a non-owner learns nothing about
        its shares."""
        with self.db.read() as view:
            rows = [
                {
                    "grantee_user_id": key[2],
                    "granted_by": row.get("granted_by"),
                    "permission": row.get("permission"),
                    "created_at": row["created_at"],
                }
                for key, row in view.prefix(CONVERSATION_SHARES, tenant_id, conversation_id)
                if row.get("granted_by") == owner_user_id
            ]
        rows.sort(key=lambda r: r["created_at"])
        return rows

    def list_shared_with(self, tenant_id: str, user_id: str) -> list[dict]:
        """Conversations reachable by ``user_id`` without owning them — the "Shared with you"
        sidebar section. Same summary fields as ``AguiStore.list_conversations`` plus
        ``shared_by`` (the owner), ``permission``, and ``seen_at`` (None = never opened, which
        badges the row).

        **Only a personal grant puts a row in this list** — the scan runs over the caller's
        grants alone. A live org link is reachable by anyone in the tenant who holds the URL,
        which is what the share modal promises ("anyone in your organization *with the link*") —
        surfacing link-only conversations here would instead hand every conversation to every
        member of the tenant unasked. The link still *raises* the permission of a row that is
        here via a grant — a read grant plus a write link is a write row — and ``seen_at`` comes
        from the grant alone, so an already-opened grant is not re-badged by the link.
        Gravestones and the caller's own conversations are excluded.
        """
        out: list[dict] = []
        with self.db.read() as view:
            for key, _ in view.prefix(SHARES_BY_GRANTEE, tenant_id, user_id):
                conversation_id = key[2]
                grant = view.get(CONVERSATION_SHARES, (tenant_id, conversation_id, user_id))
                if grant is None:
                    continue
                conv = view.get(CONVERSATIONS, (tenant_id, conversation_id))
                if conv is None or conv["status"] == "deleted" or conv.get("user_id") == user_id:
                    continue
                permission = parse_permission(grant.get("permission"))
                live = self._live_link(view, tenant_id, conversation_id)
                if live is not None:
                    permission = highest(permission, parse_permission(live[1].get("permission")))
                out.append(
                    {
                        "conversation_id": conversation_id,
                        "sdk": conv.get("sdk"),
                        "status": conv.get("status"),
                        "title": conv.get("title"),
                        "created_at": conv["created_at"],
                        "updated_at": conv["updated_at"],
                        "shared_by": grant.get("granted_by"),
                        "permission": permission.value,
                        "via_grant": True,
                        "seen_at": grant.get("seen_at"),
                    }
                )
        out.sort(key=lambda r: r["updated_at"], reverse=True)
        return out

    def blob_is_shared_with(self, tenant_id: str, blob_ref: str, user_id: str) -> bool:
        """Whether ``user_id`` may download ``blob_ref`` by virtue of sharing — the blob is
        *linked* (``link=True`` — an attachment or artifact the server stored; never a mention)
        to a live conversation they hold a grant on or that carries a live org link. OR'd with
        ``AguiStore.owns_blob`` by the ``/blobs`` route, so images and artifacts in a shared
        conversation load for its recipients. Memory blobs are never linked, so agent memory
        stays unreachable to a recipient of either kind."""
        with self.db.read() as view:
            for key, _ in view.prefix(BLOB_REFS, tenant_id, blob_ref):
                conversation_id = key[2]
                cb = view.get(CONVERSATION_BLOBS, (tenant_id, conversation_id, blob_ref))
                if cb is None or not cb.get("link"):
                    continue
                conv = view.get(CONVERSATIONS, (tenant_id, conversation_id))
                if conv is None or conv["status"] == "deleted":
                    continue
                if view.get(CONVERSATION_SHARES, (tenant_id, conversation_id, user_id)) is not None:
                    return True
                if self._live_link(view, tenant_id, conversation_id) is not None:
                    return True
        return False

    # --- pending shares (an email with no account yet) -------------------------------------------

    def upsert_pending_share(
        self, tenant_id: str, conversation_id: str, email: str, granted_by: str, permission: Permission
    ) -> bool:
        """Address a share to an email that has no account yet. Owner-scoped (``False`` if
        ``granted_by`` doesn't own the conversation). Re-inviting the same address updates the
        permission rather than stacking rows. The address is lowercased here so the claim lookup
        is a plain key equality.

        The row expires after ``pending_share_ttl_days()``; re-inviting restarts that clock,
        which is what "invite them again" should mean. Expired rows for this conversation are
        swept on the way past — cheap, bounded, and it keeps a mistyped address from
        accumulating forever."""
        normalized = email.strip().lower()
        now = now_utc()
        with self.db.write_sync(SHARES_MODULE.module_id, replicate=Context(tenant_id, conversation_id)) as txn:
            if not self._owns(txn, tenant_id, conversation_id, granted_by):
                return False
            for key, row in txn.prefix(PENDING_SHARES, tenant_id, conversation_id):
                expires = row.get("expires_at")
                if expires is not None and expires <= now:
                    txn.delete(PENDING_SHARES, key)
                    txn.delete(PENDING_SHARES_BY_EMAIL, (tenant_id, key[2], conversation_id))
            existing = txn.get(PENDING_SHARES, (tenant_id, conversation_id, normalized))
            txn.put(
                PENDING_SHARES,
                (tenant_id, conversation_id, normalized),
                {
                    "permission": permission.value,
                    "granted_by": granted_by,
                    "expires_at": now + timedelta(days=pending_share_ttl_days()),
                    "created_at": existing["created_at"] if existing else now,
                },
            )
            txn.put(PENDING_SHARES_BY_EMAIL, (tenant_id, normalized, conversation_id), {})
            return True

    def import_pending_share(
        self,
        txn: WriteView,
        tenant_id: str,
        conversation_id: str,
        email: str,
        granted_by: str,
        *,
        created_at: datetime,
        permission: Permission = Permission.READ,
    ) -> None:
        """Import a standing email grant in the caller's conversation-import transaction.

        Historical grants have no invitation expiry. A verified email is still
        required to claim them. Refuse collisions instead of changing live access.
        """
        if not self._owns(txn, tenant_id, conversation_id, granted_by):
            raise ValueError("Imported share requires the conversation owner")
        normalized = email.strip().lower()
        if not normalized or "@" not in normalized:
            raise ValueError("Imported share requires a recipient email")
        key = (tenant_id, conversation_id, normalized)
        if txn.get(PENDING_SHARES, key) is not None:
            raise ValueError("Imported share conflicts with an existing invitation")
        writer = txn.scoped(SHARES_MODULE.module_id)
        writer.put(
            PENDING_SHARES,
            key,
            {
                "permission": permission.value,
                "granted_by": granted_by,
                "expires_at": None,
                "created_at": created_at,
            },
        )
        writer.put(PENDING_SHARES_BY_EMAIL, (tenant_id, normalized, conversation_id), {})

    def list_pending_shares(self, tenant_id: str, conversation_id: str, owner_user_id: str) -> list[dict]:
        """The owner's outstanding email invites — addresses that have not signed in yet.
        Owner-scoped via the conversation, like :meth:`list_shares`. Expired rows are hidden
        rather than shown as still-waiting: an invite the claim would no longer honour must not
        read as live."""
        now = now_utc()
        with self.db.read() as view:
            if not self._owns(view, tenant_id, conversation_id, owner_user_id):
                return []
            rows = [
                {
                    "email": key[2],
                    "permission": row.get("permission"),
                    "expires_at": row.get("expires_at"),
                    "created_at": row["created_at"],
                }
                for key, row in view.prefix(PENDING_SHARES, tenant_id, conversation_id)
                if row.get("expires_at") is None or row["expires_at"] > now
            ]
        rows.sort(key=lambda r: r["created_at"])
        return rows

    def delete_pending_share(self, tenant_id: str, conversation_id: str, email: str, owner_user_id: str) -> bool:
        """Cancel a pending invite, owner-scoped via ``granted_by`` (the same trick
        :meth:`delete_share` uses). Idempotent."""
        normalized = email.strip().lower()
        with self.db.write_sync(SHARES_MODULE.module_id, replicate=Context(tenant_id, conversation_id)) as txn:
            row = txn.get(PENDING_SHARES, (tenant_id, conversation_id, normalized))
            if row is None or row.get("granted_by") != owner_user_id:
                return False
            txn.delete(PENDING_SHARES, (tenant_id, conversation_id, normalized))
            txn.delete(PENDING_SHARES_BY_EMAIL, (tenant_id, normalized, conversation_id))
            return True

    def pending_permission(self, tenant_id: str, conversation_id: str, email: str) -> Permission:
        """The permission a pending share addressed to ``email`` would grant on this conversation
        — read-only, which is what lets the access decision honour an email invite before any
        enrichment hook has converted it into a real grant. Same verified-address obligation as
        :meth:`claim_pending_shares`: the caller gates on ``Principal.email_verified``. An expired
        row answers ``NONE`` but is left in place — this runs where only read views are allowed,
        so sweeping is the claim's job."""
        normalized = email.strip().lower()
        if not normalized:
            return Permission.NONE
        with self.db.read() as view:
            row = view.get(PENDING_SHARES, (tenant_id, conversation_id, normalized))
        if row is None:
            return Permission.NONE
        expires = row.get("expires_at")
        if expires is not None and expires <= now_utc():
            return Permission.NONE
        return parse_permission(row.get("permission"))

    def claim_pending_shares(self, tenant_id: str, user_id: str, email: str) -> int:
        """Convert every pending share addressed to ``email`` into a real grant for ``user_id``,
        and delete the pending rows. Returns how many were claimed.

        **The caller must have verified the address** (``Principal.email_verified``) — this store
        method cannot check that, and an unverified or self-asserted address claiming a grant is
        the one way sharing could be widened by a stranger. The serve routes gate on it.

        One transaction, so a crash cannot drop a pending share without granting it. Pending
        rows whose conversation has since been erased are skipped and swept: erasure removes
        them, but a row surviving a race must not resurrect as a grant on a gravestone. An
        existing (possibly higher) grant is left alone. An expired row is not claimed, but it
        *is* deleted alongside the claimed ones, so the wait ending is also the row's end.
        """
        normalized = email.strip().lower()
        if not normalized:
            return 0
        now = now_utc()
        claimed = 0
        with self.db.write_sync(SHARES_MODULE.module_id, replicate=Context(tenant_id)) as txn:
            for key, pending in txn.prefix(PENDING_SHARES_BY_EMAIL, tenant_id, normalized):
                conversation_id = key[2]
                row = txn.get(PENDING_SHARES, (tenant_id, conversation_id, normalized))
                txn.delete(PENDING_SHARES, (tenant_id, conversation_id, normalized))
                txn.delete(PENDING_SHARES_BY_EMAIL, key)
                if row is None:
                    continue
                expires = row.get("expires_at")
                if expires is not None and expires <= now:
                    continue
                conv = txn.get(CONVERSATIONS, (tenant_id, conversation_id))
                if conv is None or conv["status"] == "deleted" or conv.get("user_id") == user_id:
                    continue
                if txn.get(CONVERSATION_SHARES, (tenant_id, conversation_id, user_id)) is not None:
                    continue
                self._put_grant(
                    txn,
                    tenant_id,
                    conversation_id,
                    user_id,
                    {
                        "permission": row.get("permission"),
                        "granted_by": row.get("granted_by"),
                        "seen_at": None,
                        "created_at": now,
                    },
                )
                claimed += 1
        return claimed

    # --- the org link (a standing grant to the whole tenant) -------------------------------------

    def upsert_org_link(
        self, tenant_id: str, conversation_id: str, created_by: str, permission: Permission
    ) -> dict | None:
        """Mint the conversation's org link, or re-permission the one it already has.
        Owner-scoped: ``None`` if ``created_by`` doesn't own the conversation. Returns
        ``{token, permission}``.

        A live link is **updated in place**, deliberately: the token is a URL people have
        already pasted into a channel, and switching a share from read to can-reply must not
        silently break every copy of it. Rotating the token is a separate, explicit act —
        revoke, then create. "At most one live link" is structural now: ``share_link_live`` is
        keyed by the conversation, so two concurrent mints resolve to whichever write lands
        second re-permissioning the first one's row (the exclusive writer removes the race the
        old partial unique index guarded)."""
        with self.db.write_sync(SHARES_MODULE.module_id, replicate=Context(tenant_id, conversation_id)) as txn:
            if not self._owns(txn, tenant_id, conversation_id, created_by):
                return None
            live = self._live_link(txn, tenant_id, conversation_id)
            if live is not None:
                token, row = live
                row["permission"] = permission.value
                txn.put(SHARE_LINKS, (token,), row)
                return {"token": token, "permission": permission}
            token = secrets.token_urlsafe(_SHARE_TOKEN_BYTES)
            txn.put(
                SHARE_LINKS,
                (token,),
                {
                    "tenant_id": tenant_id,
                    "conversation_id": conversation_id,
                    "created_by": created_by,
                    "permission": permission.value,
                    "revoked_at": None,
                    "created_at": now_utc(),
                },
            )
            txn.put(SHARE_LINKS_BY_CONV, (tenant_id, conversation_id, token), {})
            txn.put(SHARE_LINK_LIVE, (tenant_id, conversation_id), {"token": token})
            return {"token": token, "permission": permission}

    def get_org_link(self, tenant_id: str, conversation_id: str, owner_user_id: str) -> dict | None:
        """The conversation's live org link as ``{token, permission}``, or ``None``. Owner-scoped
        via the conversation — what the share modal renders next to the copy/revoke controls."""
        with self.db.read() as view:
            if not self._owns(view, tenant_id, conversation_id, owner_user_id):
                return None
            live = self._live_link(view, tenant_id, conversation_id)
            if live is None:
                return None
            token, row = live
            return {"token": token, "permission": parse_permission(row.get("permission"))}

    def resolve_link(self, token: str, tenant_id: str) -> str | None:
        """Which conversation a live org link points at, for a caller in ``tenant_id`` — how
        opening a shared URL finds the conversation to load. Returns ``None`` for an unknown,
        revoked or other-tenant token, all indistinguishable to the caller on purpose: a token
        is unguessable, so the only way to probe here is to already hold one.

        Grants nothing by itself. The subsequent conversation read runs
        :meth:`effective_permission`, which consults the same live-link row — so a link revoked
        between the two calls correctly denies.
        """
        with self.db.read() as view:
            row = view.get(SHARE_LINKS, (token,))
        if row is None or row.get("revoked_at") is not None or row.get("tenant_id") != tenant_id:
            return None
        return row.get("conversation_id")

    def revoke_link(self, tenant_id: str, conversation_id: str, token: str, owner_user_id: str) -> bool:
        """Revoke the org link, owner-scoped. Returns ``True`` if a live link was revoked.

        Revoking genuinely withdraws access: the link *was* the grant, so nobody keeps
        link-derived reach afterwards. Direct grants are untouched — those were given per person
        and are revoked per person.
        """
        with self.db.write_sync(SHARES_MODULE.module_id, replicate=Context(tenant_id, conversation_id)) as txn:
            if not self._owns(txn, tenant_id, conversation_id, owner_user_id):
                return False
            row = txn.get(SHARE_LINKS, (token,))
            if (
                row is None
                or row.get("revoked_at") is not None
                or row.get("tenant_id") != tenant_id
                or row.get("conversation_id") != conversation_id
            ):
                return False
            row["revoked_at"] = now_utc()
            txn.put(SHARE_LINKS, (token,), row)
            pointer = txn.get(SHARE_LINK_LIVE, (tenant_id, conversation_id))
            if pointer is not None and pointer.get("token") == token:
                txn.delete(SHARE_LINK_LIVE, (tenant_id, conversation_id))
            return True
