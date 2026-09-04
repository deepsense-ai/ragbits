"""Persistence for the serving layer: the AG-UI event log, agent-memory pointers, and conversation shares.

``AguiStore`` extends the shared ``HistoryStore`` write path (same conversation registry, same
``turns``/``llm_calls`` tables, same turn transaction), but the serve path does NOT write
per-message ``messages`` rows: the user-displayed record is the AG-UI event log and the
agent-side record is an opaque memory journal / session transcript. Sequencing therefore runs
over ``agui_events`` instead of ``messages``.

Unlike the per-SDK stores, ``sdk`` is an instance attribute here: one conversation is served by
one agent adapter, and the adapter's SDK name tags the conversation and its usage rows.

Blob entitlements ride ``core/conversation_blobs``: a ``link=True`` entry (written only at the
server's own blob-materialization points) grants download access; a ``mention=True`` entry —
written whenever a ref merely appears in an event payload — exists ONLY so erase-time GC can
answer "is this blob referenced anywhere" without scanning transcripts. A mention must never
grant access; ``owns_blob``/``blob_is_shared_with`` honor ``link`` alone.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Callable
from datetime import timedelta
from enum import Enum
from typing import TYPE_CHECKING

from rb2.db import Context, Database, ReadView, WriteView

from rb2.config import event_log_redaction_enabled
from rb2.core.redaction import redact_value
from rb2.history.blobs import extract_blob_refs, record_blob_refs
from rb2.history.local_first import reader_for, supplemented_get, supplemented_prefix
from rb2.history.pricing import ModelPrice, call_row_cost_usd, price_call, price_calls
from rb2.history.tables import (
    AGUI_EVENTS,
    BLOB_REFS,
    CONVERSATION_BLOBS,
    CONVERSATION_SHARES,
    CONVERSATIONS,
    CONVERSATIONS_BY_UPDATED,
    CORE,
    PENDING_SHARES,
    PENDING_SHARES_BY_EMAIL,
    SHARE_LINK_LIVE,
    SHARE_LINKS,
    SHARE_LINKS_BY_CONV,
    SHARES_BY_GRANTEE,
    TURNS,
    now_utc,
)

from .config import pending_share_ttl_days

if TYPE_CHECKING:
    from rb2.core.adapter import TurnContext

_SHARE_TOKEN_BYTES = 32  # secrets.token_urlsafe entropy, matching session ids / OAuth states


def owned_by(row_user_id: str | None, caller_user_id: str, *, allow_null_owner: bool) -> bool:
    """The one owner-scoping predicate every conversation/blob read below uses.

    ``allow_null_owner`` (pass ``principal.anonymous``) admits rows with no real owner —
    conversations created while auth was off — but only for a caller who is *itself* anonymous;
    per-user isolation is meaningless without real auth in play. Read off the principal rather
    than a process-global flag, so a server handing out real principals never relaxes the check
    for them (ADR 0039)."""
    if row_user_id is None:
        return allow_null_owner
    return row_user_id == caller_user_id


logger = logging.getLogger("serve.store")


def redacted_events(events: list[dict], conversation_id: str) -> list[dict]:
    """One turn's wire events with every credential in them replaced by a labelled placeholder.

    The second of ADR 0057's two interventions, and the one that covers what the first cannot: a
    tool result is screened before the model ever sees it (``rb2.core.tools.screened``), but a
    secret a user pasted straight into the composer was never tool-mediated and reaches the log
    unscreened. This is where that is taken out.

    It must run **outside** the write transaction — a pure transform over dicts has no business
    holding redb's process-wide exclusive writer while it works, and a big pasted payload would
    serialise every other conversation's commit behind the scan. The turn path
    (``runtime._persist_turn``) therefore calls this *before* opening ``store.turn(...)`` and
    passes ``pre_redacted=True`` to ``append_events``; the ``append_events`` default covers any
    caller that skipped this step, at the cost of scanning inside its own transaction.

    **Event by event, deliberately.** Redacting the turn's list in one walk made the detector's node
    bound a bound on the whole *turn*: a long streamed answer is one delta event per token chunk, so
    a few thousand of them exceeded it and every event in that turn — including the one holding the
    secret — was persisted unredacted. Per event, the bound guards what it was written to guard (a
    single pathological shape) and a failure degrades that one event, which is the convention this
    codebase already keeps for a degraded path: fail the one thing, never the whole endpoint, and
    always say so. The known price: a credential split *across* delta events — the model streaming
    a secret back in its own words, one fragment per token chunk — matches no rule in any single
    event and persists unredacted (recorded in ADR 0057's consequences). The tool-result screen is
    what keeps a secret out of the model's mouth in the first place; this pass catches content that
    arrives in one event, not content the model retells.

    Fail-open and loud: an event the detector cannot handle is persisted as it came, never dropped.
    A screening bug that silently ate a user's turn would be a strictly worse outcome than the leak
    it was meant to prevent. The first failure carries the traceback; the rest are counted, so one
    bad turn cannot bury the log line an operator needs to see.

    Not to be confused with erasure (ADR 0041): erasure deletes a scope on request, this rewrites
    one field's content on the way in, and neither substitutes for the other.
    """
    if not events or not event_log_redaction_enabled():
        return events

    redacted: list[dict] = []
    found: set[str] = set()
    failures = 0
    for event in events:
        try:
            scrubbed, hits = redact_value(event)
        except Exception:
            if failures == 0:
                logger.exception(
                    "Event-log redaction failed for conversation %s — persisting that event unredacted",
                    conversation_id,
                )
            failures += 1
            redacted.append(event)
            continue
        found.update(hits)
        redacted.append(scrubbed)

    if failures > 1:
        logger.error("%d further events in conversation %s were persisted unredacted", failures - 1, conversation_id)
    if found:
        logger.warning("Redacted %s out of conversation %s's event log", ", ".join(sorted(found)), conversation_id)
    return redacted


class AguiStore(HistoryStore):
    """AG-UI event log + memory pointers, sharing HistoryStore's conversations/turns/llm_calls."""

    def __init__(self, db: Database, sdk: str = "agui") -> None:
        super().__init__(db)
        self.sdk = sdk

    # --- AG-UI event log -----------------------------------------------------------------------

    def append_events(
        self,
        tenant_id: str,
        conversation_id: str,
        turn_index: int,
        run_id: str | None,
        events: list[dict],
        *,
        pre_redacted: bool = False,
    ) -> int:
        """Append one turn's AG-UI events (wire-format dicts) in stream order.

        Call under ``store.turn(...)`` — the last-key+1 seq allocation relies on the write
        transaction. Also records a ``mention`` blob-ref entry for every ref that appears in the
        payloads, so erase-time GC never has to scan transcripts (mentions grant nothing).

        Every event is **redacted of credentials on the way in** (ADR 0057). This is the one write
        point for the log — and the outbox envelope is built from the rows this transaction writes,
        so redacting here is also what the aggregate receives, with no second transform to keep in
        step. The turn path already ran ``redacted_events`` before opening its transaction (the
        scan must not hold the exclusive writer) and says so with ``pre_redacted=True``; the
        default re-scans so a direct caller cannot append an unredacted event by omission. It is deliberately the *only* history this touches: the memory journal written in the
        same transaction is what replays into the model, and rewriting that would move the prompt
        prefix and invalidate the provider cache for every turn after it. The log is read by people;
        memory is read by the model. Only the first can afford to change.
        """
        if not pre_redacted:
            events = redacted_events(events, conversation_id)
        with self._write(tenant_id, conversation_id) as txn:
            last = txn.last(AGUI_EVENTS, tenant_id, conversation_id)
            seq = (last[0][2] + 1) if last is not None else 0
            now = now_utc()
            mentioned: set[str] = set()
            for offset, event in enumerate(events):
                txn.put(
                    AGUI_EVENTS,
                    (tenant_id, conversation_id, seq + offset),
                    {
                        "turn_index": turn_index,
                        "run_id": run_id,
                        "event_type": str(event.get("type", "")),
                        "event": event,
                        "created_at": now,
                    },
                )
                mentioned |= extract_blob_refs(event)
            if mentioned:
                record_blob_refs(txn, tenant_id, conversation_id, mentioned, link=False)
            self._touch_row(txn, tenant_id, conversation_id)
        return len(events)

    def load_events(self, tenant_id: str, conversation_id: str) -> list[dict]:
        """The conversation's full AG-UI event log, ordered: rows of {seq, turn_index, run_id, event}."""
        with self._view() as view:
            rows = view.prefix(AGUI_EVENTS, tenant_id, conversation_id)
        return self._event_rows(rows)

    @staticmethod
    def _event_rows(rows: list[tuple[tuple, dict]]) -> list[dict]:
        return [
            {"seq": key[2], "turn_index": row["turn_index"], "run_id": row.get("run_id"), "event": row["event"]}
            for key, row in rows
        ]

    def next_turn_index(self, tenant_id: str, conversation_id: str) -> int:
        """Next turn index — over the event log AND usage rows (a failed pre-stream turn writes
        only a ``turns`` row; it must still consume an index). Safe inside ``turn()``."""
        with self._view() as view:
            last_event = view.last(AGUI_EVENTS, tenant_id, conversation_id)
            last_turn = view.last(TURNS, tenant_id, conversation_id)
        from_events = last_event[1]["turn_index"] if last_event is not None else -1
        from_turns = last_turn[0][2] if last_turn is not None else -1
        return max(from_events, from_turns) + 1

    # --- per-turn usage (public wrapper; the serve path has no codec) ---------------------------

    def append_usage(
        self,
        tenant_id: str,
        conversation_id: str,
        turn_index: int,
        provider: str | None,
        model: str | None,
        usage: dict,
        *,
        actor_user_id: str | None = None,
        channel: str | None = None,
    ) -> None:
        """Record the turn's token totals, tagged with who drove it and which channel admitted it.

        The serve path is the only one that knows an actor — a shared conversation can be
        continued by a write grantee, not just its owner, so billing must not assume the two are
        the same. The runner stores' wrappers pass nothing and record None.
        """
        self._append_turn(
            tenant_id, conversation_id, turn_index, provider, model, usage, actor_user_id=actor_user_id, channel=channel
        )

    # --- conversation registry extras -----------------------------------------------------------

    def get_conversation(self, tenant_id: str, conversation_id: str) -> dict | None:
        """The conversation's registry row — an erased gravestone reads as nonexistent.

        Deliberately tenant-scoped only, not owner-scoped: ``/agui``'s continuation path needs
        the row regardless of who's asking, to tell "doesn't exist" (start fresh) apart from
        "exists but isn't mine" (refuse). Callers that need an owner check apply
        :func:`owned_by` to the returned ``user_id`` themselves.
        """
        with self._view() as view:
            row = view.get(CONVERSATIONS, (tenant_id, conversation_id))
        return self._conversation_row(tenant_id, conversation_id, row)

    @staticmethod
    def _conversation_row(tenant_id: str, conversation_id: str, row: dict | None) -> dict | None:
        if row is None or row["status"] == "deleted":
            return None
        return {
            "conversation_id": conversation_id,
            "tenant_id": tenant_id,
            "sdk": row.get("sdk"),
            "status": row.get("status"),
            "title": row.get("title"),
            "provider_session_id": row.get("provider_session_id"),
            "user_id": row.get("user_id"),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def get_annotations(self, tenant_id: str, conversation_id: str) -> dict | None:
        """The conversation's write-time annotations (``metadata.annotations``), or None.

        The read side of :meth:`store_annotations` — lets a consumer act on prior labels (e.g.
        detect a topic shift). An erased gravestone reads as nonexistent.
        """
        with self._view() as view:
            row = view.get(CONVERSATIONS, (tenant_id, conversation_id))
        if row is None or row["status"] == "deleted":
            return None
        return (row.get("metadata") or {}).get("annotations")

    def store_annotations(
        self,
        tenant_id: str,
        conversation_id: str,
        turn_index: int,
        applied: dict[str, AppliedAnnotation],
        *,
        merge: Callable[[dict, dict[str, AppliedAnnotation], int], dict],
    ) -> None:
        """This repo's ``AnnotationStore`` implementation: merge one turn's pre-classified results
        into ``conversations.metadata.annotations``. No-op when ``applied`` is empty. The merge
        semantics (sticky ``seen``, stamps) are the contract package's
        (:func:`rb2.annotations.merge_annotations`) and arrive as ``merge`` — core imports no
        extension (ADR 0037); this method owns only the storage: our table, our
        transaction, our gravestone rule. Inside the turn transaction (``in_commit``)
        it shares the turn's atomicity; the background path runs it as its own transaction —
        either way the exclusive writer makes the read-merge-write race-free.
        """
        if not applied:
            return
        with self._write(tenant_id, conversation_id) as txn:
            row = txn.get(CONVERSATIONS, (tenant_id, conversation_id))
            if row is None or row["status"] == "deleted":
                # An erased gravestone reads as nonexistent — re-stamping content-derived labels
                # onto it would resurrect metadata on a dead conversation and violate the privacy
                # contract. Log rather than drop silently. (Consistent with rename_conversation.)
                logger.warning("conversation %s gone before annotations could be stored — skipped", conversation_id)
                return
            metadata = row.get("metadata") or {}
            metadata["annotations"] = merge(metadata.get("annotations") or {}, applied, turn_index)
            row["metadata"] = metadata
            txn.put(CONVERSATIONS, (tenant_id, conversation_id), row)

    async def astore_annotations(
        self,
        tenant_id: str,
        conversation_id: str,
        turn_index: int,
        applied: dict[str, AppliedAnnotation],
        *,
        merge: Callable[[dict, dict[str, AppliedAnnotation], int], dict],
    ) -> None:
        """Async surface of :meth:`store_annotations` — the shape ``annotations.AnnotationStore``
        expects once the tenant is bound (``functools.partial(store.astore_annotations, tenant_id)``)."""
        await asyncio.to_thread(self.store_annotations, tenant_id, conversation_id, turn_index, applied, merge=merge)

    def set_title_if_empty(self, tenant_id: str, conversation_id: str, title: str) -> None:
        """First-turn title from the user's opening message; later turns never overwrite it."""
        with self._write(tenant_id, conversation_id) as txn:
            row = txn.get(CONVERSATIONS, (tenant_id, conversation_id))
            if row is None or row.get("title") is not None:
                return
            row["title"] = title
            txn.put(CONVERSATIONS, (tenant_id, conversation_id), row)

    def rename_conversation(
        self, tenant_id: str, conversation_id: str, title: str, user_id: str, *, allow_null_owner: bool = False
    ) -> bool:
        """User-initiated rename, unconditionally overwriting whatever title is set.

        Deliberately does not touch ``updated_at`` — that field drives the sidebar's activity
        ordering (``list_conversations``), and a cosmetic rename reordering the list would be
        surprising. Returns ``False`` if the row doesn't exist, is someone else's, or is erased
        (caller 404s in all three cases — not-found and not-yours read identically, by design).
        The write transaction serialises against purge/erase, so a rename racing a purge cannot
        re-attach content the purge just removed."""
        with self._write(tenant_id, conversation_id) as txn:
            row = txn.get(CONVERSATIONS, (tenant_id, conversation_id))
            if row is None or row["status"] == "deleted":
                return False
            if not owned_by(row.get("user_id"), user_id, allow_null_owner=allow_null_owner):
                return False
            row["title"] = title
            txn.put(CONVERSATIONS, (tenant_id, conversation_id), row)
            return True

    def list_conversations(self, tenant_id: str, user_id: str, *, allow_null_owner: bool = False) -> list[dict]:
        """Conversations for the history sidebar, most recently active first (no gravestones),
        scoped to the caller's own conversations within the tenant. A reverse scan of the
        ``conversations_by_updated`` index — already in output order."""
        out: list[dict] = []
        with self._view() as view:
            for key, _ in view.prefix(CONVERSATIONS_BY_UPDATED, tenant_id, reverse=True):
                conversation_id = key[2]
                row = view.get(CONVERSATIONS, (tenant_id, conversation_id))
                summary = self._conversation_summary(conversation_id, row, user_id, allow_null_owner=allow_null_owner)
                if summary is not None:
                    out.append(summary)
        return out

    @staticmethod
    def _conversation_summary(
        conversation_id: str, row: dict | None, user_id: str, *, allow_null_owner: bool
    ) -> dict | None:
        """One sidebar entry, or ``None`` for a gravestone or someone else's conversation."""
        if row is None or row["status"] == "deleted":
            return None
        if not owned_by(row.get("user_id"), user_id, allow_null_owner=allow_null_owner):
            return None
        return {
            "conversation_id": conversation_id,
            "sdk": row.get("sdk"),
            "status": row.get("status"),
            "title": row.get("title"),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    # --- blob entitlements ----------------------------------------------------------------------

    def link_blobs(self, tenant_id: str, conversation_id: str, refs: list[str]) -> None:
        """Record that this conversation may serve these blobs' bytes (``link=True``).

        Call under ``store.turn(...)`` with the refs the SERVER stored this turn (upload
        dehydration, emitted artifacts — ``TurnContext.blob_refs``), so the links commit
        atomically with the events that reference them. Idempotent per (conversation, ref).
        """
        with self._write(tenant_id, conversation_id) as txn:
            record_blob_refs(txn, tenant_id, conversation_id, refs, link=True)

    def owns_blob(self, tenant_id: str, blob_ref: str, user_id: str, *, allow_null_owner: bool = False) -> bool:
        """Whether ``user_id`` owns a live conversation entitled to serve ``blob_ref``'s bytes —
        through a ``link=True`` entry written when the server stored the blob for that
        conversation (:meth:`link_blobs`).

        A blob deliberately has no owner of its own: content-addressed dedup means one blob row
        can legitimately back attachments in several different users' conversations. Equally
        deliberately, ownership is never inferred from transcript *text* — a ref merely mentioned
        in a message (a ``mention`` entry, or smuggled into an attachment's url field) must not
        grant access, which is why only the server's own blob-materialization points write
        ``link=True``. Gravestones are excluded explicitly — erasure also deletes the links, but
        the predicate should not depend on that.
        """
        with self._view() as view:
            for key, entry in view.prefix(BLOB_REFS, tenant_id, blob_ref):
                conversation_id = key[2]
                cb = view.get(CONVERSATION_BLOBS, (tenant_id, conversation_id, blob_ref))
                if cb is None or not cb.get("link"):
                    continue
                row = view.get(CONVERSATIONS, (tenant_id, conversation_id))
                if row is None or row["status"] == "deleted":
                    continue
                if owned_by(row.get("user_id"), user_id, allow_null_owner=allow_null_owner):
                    return True
        return False

    # --- async wrappers ---------------------------------------------------------------------------
    # The async surface for the serving layer: each `a<name>` runs its sync counterpart in a
    # worker thread, so the event loop never blocks on the database. Reads open MVCC snapshots
    # (never block); writes serialise on redb's exclusive writer.

    #
    # The three conversation reads are **local-first, supplemented from the aggregate**
    # (ADR 0027, ``rb2.history.local_first``): a row this instance never held — written on
    # another instance before a cohort move, or before a lease handover — is fetched from the
    # aggregate and merged by id, the local row winning. With no aggregate configured nothing is
    # installed and each read is the plain local scan.

    async def aget_conversation(self, tenant_id: str, conversation_id: str) -> dict | None:
        row = await supplemented_get(self.db, CONVERSATIONS, (tenant_id, conversation_id))
        return self._conversation_row(tenant_id, conversation_id, row)

    async def aload_events(self, tenant_id: str, conversation_id: str) -> list[dict]:
        return self._event_rows(await supplemented_prefix(self.db, AGUI_EVENTS, tenant_id, conversation_id))

    async def alist_conversations(self, tenant_id: str, user_id: str, *, allow_null_owner: bool = False) -> list[dict]:
        local = asyncio.to_thread(self.list_conversations, tenant_id, user_id, allow_null_owner=allow_null_owner)
        reader = reader_for(self.db)
        if reader is None:
            return await local
        # The local list is already in ``updated_at`` order off its index; the aggregate keeps no
        # index, so its conversations are scanned whole for the tenant and the union re-sorted.
        # Local wins on a shared id: a conversation deleted here stays gone even while the
        # aggregate still holds its rows, and a title renamed here shows renamed.
        owned, remote = await asyncio.gather(local, reader.tolerant(reader.read_range(CONVERSATIONS, tenant_id), []))
        seen = {r["conversation_id"] for r in owned}
        for key, row in remote:
            conversation_id = key[1]
            if conversation_id in seen:
                continue
            summary = self._conversation_summary(conversation_id, row, user_id, allow_null_owner=allow_null_owner)
            if summary is not None:
                owned.append(summary)
        owned.sort(key=lambda r: r["updated_at"], reverse=True)
        return owned

    async def arename_conversation(
        self, tenant_id: str, conversation_id: str, title: str, user_id: str, *, allow_null_owner: bool = False
    ) -> bool:
        return await asyncio.to_thread(
            self.rename_conversation, tenant_id, conversation_id, title, user_id, allow_null_owner=allow_null_owner
        )

    async def aowns_blob(self, tenant_id: str, blob_ref: str, user_id: str, *, allow_null_owner: bool = False) -> bool:
        return await asyncio.to_thread(self.owns_blob, tenant_id, blob_ref, user_id, allow_null_owner=allow_null_owner)


class Permission(str, Enum):
    """What a caller may do with a conversation.

    Ordered: ``WRITE`` implies ``READ``. "Write" means *continue the conversation* — post a turn
    into it — and nothing more; renaming, deleting, rating and managing shares stay owner-only,
    so this is deliberately not a general permission lattice.
    """

    NONE = "none"
    READ = "read"
    WRITE = "write"

    @property
    def can_read(self) -> bool:
        return self is not Permission.NONE

    @property
    def can_write(self) -> bool:
        return self is Permission.WRITE


# Rank for "highest of several sources wins" (a person can hold both a direct grant and reach the
# same conversation through the org link). Kept next to the enum rather than as a comparison
# dunder: these are capability *sources* being merged, not values a caller should sort.
_PERMISSION_RANK = {Permission.NONE: 0, Permission.READ: 1, Permission.WRITE: 2}


def parse_permission(raw: str | None) -> Permission:
    """A stored ``permission`` string as a :class:`Permission`, defaulting to ``READ``.

    The field is an open set, so an unrecognised value must degrade to the *least* privilege that
    still explains why the row exists, never to ``WRITE`` and never to an exception on a read
    path.
    """
    return Permission.WRITE if raw == Permission.WRITE.value else Permission.READ


class ConversationShareStore:
    """Conversation sharing.

    Three tables, three ways a conversation reaches someone who does not own it:

    * ``core/conversation_shares`` — a per-person grant, carrying ``read`` or ``write``.
    * ``core/share_links`` (+ ``share_link_live`` pointer) — the conversation's *org link*. The
      live row **is** the grant for every member of its tenant; there is no redemption step and
      no per-redeemer row, so revoking it withdraws everyone's link-derived access at once.
    * ``core/pending_shares`` — a grant addressed to an email with no account yet, converted by
      :meth:`claim_pending_shares` on that address's first verified sign-in. Never consulted by
      the read path.

    All of the sharing logic lives here, in one class, so two invariants are each stated once:
    only an owner may grant (:meth:`_owns` on a live, *owned* conversation row, never a
    client-supplied claim), and :meth:`effective_permission` is the only place the sources are
    combined. The read/write paths (``AguiStore`` + the conversation routes) only ever *ask*;
    they never write a grant.
    """

    def __init__(self, db: Database) -> None:
        self.db = db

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
        with self.db.write_sync(CORE.module_id, replicate=Context(tenant_id, conversation_id)) as txn:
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
        with self.db.write_sync(CORE.module_id, replicate=Context(tenant_id, conversation_id)) as txn:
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
        with self.db.write_sync(CORE.module_id, replicate=Context(tenant_id, conversation_id)) as txn:
            row = txn.get(CONVERSATION_SHARES, (tenant_id, conversation_id, grantee_user_id))
            if row is None or row.get("seen_at") is not None:
                return
            row["seen_at"] = now_utc()
            self._put_grant(txn, tenant_id, conversation_id, grantee_user_id, row)

    def delete_share(self, tenant_id: str, conversation_id: str, grantee_user_id: str, owner_user_id: str) -> bool:
        """Revoke a grantee's access, owner-scoped. Returns ``True`` if a grant was removed. Hard
        delete — the grantee's next request 404s; there is no revoked-but-visible state. The
        ``granted_by`` match doubles as the owner check, so a non-owner revoking hits nothing."""
        with self.db.write_sync(CORE.module_id, replicate=Context(tenant_id, conversation_id)) as txn:
            row = txn.get(CONVERSATION_SHARES, (tenant_id, conversation_id, grantee_user_id))
            if row is None or row.get("granted_by") != owner_user_id:
                return False
            self._delete_grant(txn, tenant_id, conversation_id, grantee_user_id)
            return True

    def _live_link(self, view: ReadView, tenant_id: str, conversation_id: str) -> tuple[str, dict] | None:
        """The conversation's live org link as ``(token, link_row)``, or ``None``."""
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
                candidate = parse_permission(live[1].get("permission"))
                if _PERMISSION_RANK[candidate] > _PERMISSION_RANK[best]:
                    best = candidate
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
                    candidate = parse_permission(live[1].get("permission"))
                    if _PERMISSION_RANK[candidate] > _PERMISSION_RANK[permission]:
                        permission = candidate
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
        with self.db.write_sync(CORE.module_id, replicate=Context(tenant_id, conversation_id)) as txn:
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
        with self.db.write_sync(CORE.module_id, replicate=Context(tenant_id, conversation_id)) as txn:
            row = txn.get(PENDING_SHARES, (tenant_id, conversation_id, normalized))
            if row is None or row.get("granted_by") != owner_user_id:
                return False
            txn.delete(PENDING_SHARES, (tenant_id, conversation_id, normalized))
            txn.delete(PENDING_SHARES_BY_EMAIL, (tenant_id, normalized, conversation_id))
            return True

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
        with self.db.write_sync(CORE.module_id, replicate=Context(tenant_id)) as txn:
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
        with self.db.write_sync(CORE.module_id, replicate=Context(tenant_id, conversation_id)) as txn:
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
        with self.db.write_sync(CORE.module_id, replicate=Context(tenant_id, conversation_id)) as txn:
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
