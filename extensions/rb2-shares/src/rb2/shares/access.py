"""The access policy this extension contributes, and the conversation-list enrichment beside it.

Core asks two questions about a conversation whose caller does not own it — may they reach it, and
may they download its artifacts — and this is what answers them (ADR 0059). The answer itself is
unchanged from when it lived in core: the highest of ownership, a per-person grant and the
conversation's live org link (ADR 0017). Only *who owns the question* moved.

Two things ride here rather than in the policy's own methods, because they are not access
decisions:

* **The "Shared with you" section** is an ``augment_conversation_list`` hook. Core lists what the
  caller owns; this appends what was shared with them. It is enrichment, not authorization — and
  an additive, ordered, per-agent hook is the right shape for enrichment in a way it is emphatically
  not for an access decision.
* **The new-share badge** is an ``augment_conversation`` hook: first open stamps ``seen_at``.

The pending-share claim (:func:`_claim_pending`) runs lazily from **both** enrichment hooks a
recipient can arrive through — the conversation list (the ordinary case — the share is simply
*there* when they next refresh) and the first open of the conversation itself (a deep link) —
instead of hanging off a sign-in hook. A share invited by email has to become a real grant *some*
time, and the first request that would be answered differently is exactly when: no sign-in
callback, and no ordering constraint against the identity extension. The access decision itself
honours a pending invite read-only (:meth:`ConversationShareStore.pending_permission`) and never
claims: ``permission`` runs inside the persist transaction's open ``WriteView``, where opening the
claim's own write transaction would deadlock (the redb single-writer rule, CLAUDE.md).
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from rb2.core.hooks import TurnHooks
from rb2.core.identity import Principal
from rb2.core.store import Permission, highest, parse_permission
from rb2.ext.record import Permission, highest, parse_permission

from .options import SharingOptions
from .store import ConversationShareStore

if TYPE_CHECKING:
    from rb2.core.identity import UserDirectory


def _claim_pending(db: Database, principal: Principal) -> None:
    """Turn any share addressed to this principal's verified address into a real grant (ADR 0017).

    Stated once, called from both enrichment hooks a recipient can arrive through: the first open
    of the conversation (a deep link opened before the sidebar ever loaded) and the conversation
    list (the ordinary case — the share is simply *there* when they next refresh). Both hooks run
    off-thread outside any transaction, which is why the claim lives here and not in the access
    decision: ``permission`` is called inside the persist ``WriteView``, where this write would
    deadlock. Folding the claim into only one of the two hooks loses half the flow.

    Gated on ``email_verified`` — an unverified principal, or an embed token, which carries no
    address at all, must never claim a grant addressed to an address it has not proven. That is the
    one check standing between "invite by email" and "claim anyone's invite".
    """
    if principal.anonymous or not principal.email or not principal.email_verified:
        return
    ConversationShareStore(db).claim_pending_shares(principal.tenant_key, principal.user_id, principal.email)


class SharesAccess:
    """The extension's :class:`rb2.core.access.AccessPolicy`.

    Structural, not a subclass: the protocol is what core checks against, and inheriting it would
    buy an import edge for nothing.

    Both methods are called on a conversation core has already found and a caller it has already
    authenticated, and both are **sync** — ``permission`` is called from inside the persist
    transaction's open ``WriteView``, where the only thing it may take is a read view.
    """

    def __init__(self, options: SharingOptions | None = None) -> None:
        self.options = options or SharingOptions()

    def permission(self, db: Database, principal: Principal, conversation_id: str, *, is_owner: bool) -> Permission:
        """Owner ∪ per-person grant ∪ live org link ∪ pending email invite, highest wins (ADR 0017).
        Capped at ``read`` for everyone but the owner unless the host enabled ``allow_reply_grants``.

        Read-only, as the contract above demands. A pending share addressed to this caller's
        verified address is *honoured* here but not claimed — which is what makes a deep link work
        before the conversation list has ever loaded, without opening a write transaction inside
        the persist ``WriteView``; the conversion into a real grant is the enrichment hooks' job.
        Gated on ``email_verified`` — an unverified (or embed-token, which carries none) principal
        must never reach a grant addressed to an address it has not proven.
        """
        store = ConversationShareStore.for_options(db, self.options)
        best = store.effective_permission(principal.tenant_key, conversation_id, principal.user_id, is_owner=is_owner)
        if not is_owner and not principal.anonymous and principal.email and principal.email_verified:
            best = highest(best, store.pending_permission(principal.tenant_key, conversation_id, principal.email))
        return best

    def blob_is_visible(self, db: Database, principal: Principal, ref: str) -> bool:
        """Whether a share reaches this artifact — the server-written link between a blob and a
        conversation the caller may read. A mere mention of the ref in a payload never grants."""
        return ConversationShareStore.for_options(db, self.options).blob_is_shared_with(
            principal.tenant_key, ref, principal.user_id
        )


class SharesHooks(TurnHooks):
    """The conversation-list and replay enrichment.

    Subclasses :class:`rb2.core.hooks.TurnHooks` rather than matching it structurally: the
    runtime drives the *whole* lifecycle on every registered hook object — ``turn_scope`` included
    — so a duck-typed object with only the two ``augment_*`` methods breaks the first turn it sees.

    ``directory`` is resolved by the extension's own lifespan, not handed in by core: shares
    already talks to the identity seam for every one of its routes, so naming the people it
    already knows about is its own business. Widening a hook that every extension implements, for
    one caller's need, would be the wrong direction.
    """

    def __init__(self, options: SharingOptions | None = None) -> None:
        self.options = options or SharingOptions()
        self._directory: UserDirectory | None = None

    def bind_directory(self, directory: UserDirectory | None) -> None:
        """Called from the extension's lifespan, once the app has resolved its identity
        contribution. ``None`` is coherent: a server that cannot name users still lists shared
        conversations, showing raw ids where a display name would go."""
        self._directory = directory

    async def _names(self, user_ids: list[str]) -> dict[str, str]:
        if self._directory is None or not user_ids:
            return {}
        found = await self._directory.get_users_by_ids(user_ids)
        return {uid: display for uid, who in found.items() if (display := who.name or who.email)}

    async def augment_conversation_list(self, principal: Any, db: Database, payload: dict) -> dict:
        """Append the conversations shared *with* the caller, after the ones they own.

        Order is load-bearing and matches what core produced before the split: owned rows first, in
        their own order, then shared rows in theirs — not a merged sort. The row shape is core's
        ``_summary`` shape exactly, so a channel cannot tell which half assembled it.

        Sharing is off under the dev escape hatch — no grant or link can legitimately exist for a
        synthetic principal every caller collapses to — so the whole query is skipped there.
        """
        if principal.anonymous:
            return payload
        # Before listing, not after: a share invited by email lands the first time the recipient's
        # app loads, which is the whole point of never mailing them a link.
        await asyncio.to_thread(_claim_pending, db, principal)

        # The owner's half: mark the rows that have left their hands. Core lists a conversation the
        # same way whether or not anyone else can reach it, so without this an owner cannot tell a
        # shared conversation from a private one — the sidebar is where they would look.
        #
        # `owned` means owned. Reading it off the flag core stamps rather than off "every row here
        # so far" is what keeps this a fact about the rows instead of a fact about where this
        # statement sits: whose reach a caller may see is not the sort of thing that should quietly
        # change when a block moves, or when another extension's hook runs before this one and
        # appends rows of its own. For the same reason it covers the rows an earlier hook moved into
        # a sidebar section (ADR 0183): they are still the owner's, and still reach whoever they reach.
        rows = [
            *payload.get("conversations", ()),
            *(row for section in payload.get("sections", ()) for row in section.get("conversations", ())),
        ]
        owned = [row["conversation_id"] for row in rows if row.get("owned")]
        if owned:
            reach = await asyncio.to_thread(
                ConversationShareStore.for_options(db, self.options).reach_of, principal.tenant_key, owned
            )
            for row in rows:
                stamp = reach.get(row["conversation_id"]) if row.get("owned") else None
                if stamp is not None:
                    row["shared_with"] = stamp["people"]
                    row["org_link"] = stamp["org_link"]

        shared = await asyncio.to_thread(
            ConversationShareStore.for_options(db, self.options).list_shared_with,
            principal.tenant_key,
            principal.user_id,
        )
        if not shared:
            return payload
        # "shared by Alice", not "shared by google_1076…" — one batch lookup, only when something
        # is actually shared.
        sharers = await self._names(sorted({row["shared_by"] for row in shared}))
        payload["conversations"] = list(payload.get("conversations", ())) + [
            {
                "conversation_id": row["conversation_id"],
                "title": row["title"],
                "sdk": row["sdk"],
                "status": row["status"],
                "created_at": row["created_at"].isoformat(),
                "updated_at": row["updated_at"].isoformat(),
                "owned": False,
                "shared_by": sharers.get(row["shared_by"], row["shared_by"]),
                "permission": parse_permission(row["permission"]).value,
                "shared_at": row["shared_at"].isoformat(),
                # Only a personal grant is badgeable (`via_grant`): a conversation reachable purely
                # because the org link is open has no grant row to stamp, and an org-wide door is a
                # standing affordance rather than a notification addressed to anyone.
                "unseen": bool(row["via_grant"]) and row["seen_at"] is None,
            }
            for row in shared
        ]
        return payload

    async def augment_conversation(self, principal: Any, db: Database, payload: dict) -> dict:
        """First open clears the "new share" badge.

        A no-op for the owner (nothing was addressed to them) and for a link-only reader, who has
        no grant row — there is nothing personal to mark as seen.
        """
        if payload.get("owned") or principal.anonymous:
            return payload
        # First open is also the claim point for a deep link: the access decision honoured the
        # pending invite read-only, so convert it here — before the seen stamp, which needs the
        # grant row to exist.
        await asyncio.to_thread(_claim_pending, db, principal)
        store = ConversationShareStore.for_options(db, self.options)
        # Who handed it over and when, for the recipient's banner. Absent for a link-only reader.
        grant = await asyncio.to_thread(
            store.mark_share_seen, principal.tenant_key, payload["conversation_id"], principal.user_id
        )
        if grant is not None:
            sharer = grant["granted_by"]
            payload["shared_by"] = (await self._names([sharer])).get(sharer, sharer) if sharer else None
            payload["shared_at"] = grant["created_at"].isoformat()
        return payload


__all__ = ["SharesAccess", "SharesHooks"]
