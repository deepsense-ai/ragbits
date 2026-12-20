"""Persistence for the serving layer: the AG-UI event log and agent-memory pointers.

Sharing is **not** here: its rows, its store and the access decision over them are the
``rb2-shares`` extension's. What core keeps is the permission *vocabulary*
(:class:`Permission`, :func:`parse_permission`, :func:`highest`), which the runtime types its
own return values with and so cannot live in a distribution that may not be installed.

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
grant access; ``owns_blob`` — and any access policy answering for a non-owner — honors
``link`` alone.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime
from enum import Enum
from typing import TypeVar

from rb2.config import event_log_redaction_enabled
from rb2.core.redaction import redact_value
from rb2.core.screening_metrics import SCREENING_CHECKS, SCREENING_FAILURES
from rb2.db import Database
from rb2.history.blobs import extract_blob_refs, record_blob_refs
from rb2.history.local_first import reader_for, supplemented_get, supplemented_prefix
from rb2.history.stores.base import HistoryStore
from rb2.history.tables import (
    AGUI_EVENTS,
    BLOB_REFS,
    CONVERSATION_BLOBS,
    CONVERSATIONS,
    CONVERSATIONS_BY_UPDATED,
    LLM_CALLS,
    TURNS,
    now_utc,
)

#: One applied annotation, as the injected ``merge`` understands it. Opaque to the store: it only
#: hands ``applied`` to ``merge``, so the type links the two instead of naming the extension's model.
_Applied = TypeVar("_Applied")

_SHARE_TOKEN_BYTES = 32  # secrets.token_urlsafe entropy, matching session ids / OAuth states


def owned_by(row_user_id: str | None, caller_user_id: str, *, allow_null_owner: bool) -> bool:
    """The one owner-scoping predicate every conversation/blob read below uses.

    ``allow_null_owner`` (pass ``principal.anonymous``) admits rows with no real owner —
    conversations created while auth was off — but only for a caller who is *itself* anonymous;
    per-user isolation is meaningless without real auth in play. Read off the principal rather
    than a process-global flag, so a server handing out real principals never relaxes the check
    for them."""
    if row_user_id is None:
        return allow_null_owner
    return row_user_id == caller_user_id


logger = logging.getLogger("serve.store")

#: ``conversations.metadata`` key of the marker a commit that failed after its writer moved on leaves
#: for the conversation's next turn: ``{"at": <iso timestamp>, "user_id": <writer>}``.
UNSAVED_TURN_KEY = "unsaved_turn"


def redacted_events(events: list[dict], conversation_id: str) -> list[dict]:
    """One turn's wire events with every credential in them replaced by a labelled placeholder.

    The second of the two redaction interventions, and the one that covers what the first cannot: a
    tool result is screened before the model ever sees it (``rb2.core.tools.screened``), but a
    secret a user pasted straight into the composer was never tool-mediated and reaches the log
    unscreened. This is where that is taken out.

    It must run **outside** the write transaction — a pure transform over dicts has no business
    holding redb's process-wide exclusive writer while it works, and a big pasted payload would
    serialise every other conversation's commit behind the scan. The turn path
    (``runtime._persist_turn``) therefore calls this *before* opening ``store.turn(...)`` and
    passes ``pre_redacted=True`` to ``append_events``; the ``append_events`` default covers any
    caller that skipped this step, at the cost of scanning inside its own transaction.

    Delta contents are scanned as logical messages before per-event scanning, so a credential
    split across stream fragments is detected. Fail-open and loud: content the detector cannot
    handle is persisted as it came, never dropped, and the failure is logged and counted. No
    detection is promised for secrets outside the detector's finite pattern set.
    """
    if not events or not event_log_redaction_enabled():
        return events

    SCREENING_CHECKS.inc(boundary="history")
    events = [dict(event) for event in events]
    groups: dict[tuple, list[int]] = {}
    for index, event in enumerate(events):
        kind = event.get("type")
        if kind in {"TEXT_MESSAGE_CONTENT", "TOOL_CALL_ARGS", "REASONING_MESSAGE_CONTENT"}:
            key = (kind, event.get("messageId"), event.get("toolCallId"))
            if isinstance(event.get("delta"), str):
                groups.setdefault(key, []).append(index)
    for indices in groups.values():
        content = "".join(events[i]["delta"] for i in indices)
        try:
            scrubbed, _ = redact_value(content)
        except Exception:
            SCREENING_FAILURES.inc(boundary="history")
            logger.error("Event-log redaction failed for conversation %s — persisting it unredacted", conversation_id)
            scrubbed = content
        if scrubbed != content:
            events[indices[0]]["delta"] = scrubbed
            for index in indices[1:]:
                events[index]["delta"] = ""
    redacted: list[dict] = []
    for event in events:
        try:
            scrubbed, _ = redact_value(event)
        except Exception:
            SCREENING_FAILURES.inc(boundary="history")
            logger.error("Event-log redaction failed for conversation %s — persisting it unredacted", conversation_id)
            scrubbed = event
        redacted.append(scrubbed)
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
        created_at: datetime | None = None,
    ) -> int:
        """Append one turn's AG-UI events (wire-format dicts) in stream order.

        ``created_at`` preserves a known source timestamp during historical import;
        omitted timestamps use the serving clock.

        Call under ``store.turn(...)`` — the last-key+1 seq allocation relies on the write
        transaction. Also records a ``mention`` blob-ref entry for every ref that appears in the
        payloads, so erase-time GC never has to scan transcripts (mentions grant nothing).

        Every event is **redacted of credentials on the way in**. This is the one write
        point for the log — and the outbox envelope is built from the rows this transaction writes,
        so redacting here is also what the aggregate receives, with no second transform to keep in
        step. The turn path already ran ``redacted_events`` before opening its transaction (the
        scan must not hold the exclusive writer) and says so with ``pre_redacted=True``; the
        default re-scans so a direct caller cannot append an unredacted event by omission. It is
        deliberately the *only* history this touches: the memory journal written in the
        same transaction is what replays into the model, and rewriting that would move the prompt
        prefix and invalidate the provider cache for every turn after it. The log is read by people;
        memory is read by the model. Only the first can afford to change.
        """
        if created_at is not None and (created_at.tzinfo is None or created_at.utcoffset() is None):
            raise ValueError("Historical event timestamps must include a timezone")
        if not pre_redacted:
            events = redacted_events(events, conversation_id)
        with self._write(tenant_id, conversation_id) as txn:
            last = txn.last(AGUI_EVENTS, tenant_id, conversation_id)
            seq = (last[0][2] + 1) if last is not None else 0
            now = created_at if created_at is not None else now_utc()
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
            "channel": row.get("channel"),
            "status": row.get("status"),
            "title": row.get("title"),
            "provider_session_id": row.get("provider_session_id"),
            "user_id": row.get("user_id"),
            # The conversation it was started from; may name one erased since.
            "parent_conversation_id": row.get("parent_conversation_id"),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            # Content-free: when, and for whom, the last turn's commit failed unwatched.
            UNSAVED_TURN_KEY: (row.get("metadata") or {}).get(UNSAVED_TURN_KEY),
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
        applied: dict[str, _Applied],
        *,
        merge: Callable[[dict, dict[str, _Applied], int], dict],
    ) -> None:
        """This repo's ``AnnotationStore`` implementation: merge one turn's pre-classified results
        into ``conversations.metadata.annotations``. No-op when ``applied`` is empty. The merge
        semantics (sticky ``seen``, stamps) are the contract package's
        (:func:`rb2.annotations.merge_annotations`) and arrive as ``merge`` — core imports no
        extension; this method owns only the storage: our table, our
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

    def set_pending_resumes(self, tenant_id: str, conversation_id: str, actor: str, ids: dict[str, str]) -> None:
        """Replace the previous turn's interrupt ids in the turn transaction. Never store arguments here."""
        with self._write(tenant_id, conversation_id) as txn:
            key = tenant_id, conversation_id
            row = txn.get(CONVERSATIONS, key)
            if row is None or row["status"] == "deleted":
                return
            metadata = row.get("metadata") or {}
            if ids:
                metadata["pending_resumes"] = {"actor": actor, "ids": ids}
            elif metadata.pop("pending_resumes", None) is None:
                return
            row["metadata"] = metadata
            txn.put(CONVERSATIONS, key, row)

    def claim_resumes(self, tenant_id: str, conversation_id: str, actor: str, ids: list[str]) -> dict[str, str] | None:
        """Consume one complete batch before side effects, even if the resumed run later fails."""
        with self._write(tenant_id, conversation_id) as txn:
            key = tenant_id, conversation_id
            row = txn.get(CONVERSATIONS, key)
            if not row or row["status"] == "deleted":
                return None
            pending = (row.get("metadata") or {}).get("pending_resumes")
            if not pending or pending["actor"] != actor:
                return None
            issued = pending["ids"]
            if len(ids) != len(issued) or set(ids) != set(issued):
                return None
            del row["metadata"]["pending_resumes"]
            txn.put(CONVERSATIONS, key, row)
            return issued

    def mark_unsaved_turn(self, tenant_id: str, conversation_id: str, marker: dict | None) -> None:
        """Set (``marker``) or clear (``None``) the content-free :data:`UNSAVED_TURN_KEY` marker a
        commit that failed after its writer moved on leaves for the conversation's next turn.
        A gone or erased conversation is left alone: there is no next turn to tell."""
        with self._write(tenant_id, conversation_id) as txn:
            row = txn.get(CONVERSATIONS, (tenant_id, conversation_id))
            if row is None or row["status"] == "deleted":
                return
            metadata = row.get("metadata") or {}
            if marker is None:
                if UNSAVED_TURN_KEY not in metadata:
                    return
                metadata.pop(UNSAVED_TURN_KEY)
            else:
                metadata[UNSAVED_TURN_KEY] = marker
            row["metadata"] = metadata
            txn.put(CONVERSATIONS, (tenant_id, conversation_id), row)

    async def astore_annotations(
        self,
        tenant_id: str,
        conversation_id: str,
        turn_index: int,
        applied: dict[str, _Applied],
        *,
        merge: Callable[[dict, dict[str, _Applied], int], dict],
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
            "channel": row.get("channel"),
            "status": row.get("status"),
            "title": row.get("title"),
            "parent_conversation_id": row.get("parent_conversation_id"),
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
    # (``rb2.history.local_first``): a row this instance never held — written on
    # another instance before a cohort move, or before a lease handover — is fetched from the
    # aggregate and merged by id, the local row winning. With no aggregate configured nothing is
    # installed and each read is the plain local scan.

    async def aget_conversation(self, tenant_id: str, conversation_id: str) -> dict | None:
        row = await supplemented_get(self.db, CONVERSATIONS, (tenant_id, conversation_id))
        return self._conversation_row(tenant_id, conversation_id, row)

    async def aload_events(self, tenant_id: str, conversation_id: str) -> list[dict]:
        return self._event_rows(await supplemented_prefix(self.db, AGUI_EVENTS, tenant_id, conversation_id))

    async def allm_calls(self, tenant_id: str, conversation_id: str) -> list[dict]:
        return self._llm_call_rows(await supplemented_prefix(self.db, LLM_CALLS, tenant_id, conversation_id))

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


def highest(*permissions: Permission) -> Permission:
    """The strongest of several capability sources — how ownership, a per-person grant and a live
    org link combine into one answer.

    Public because merging sources is part of the permission *vocabulary*, which stays in core even
    though the sources themselves belong to whichever extension implements sharing. The
    alternative — the extension reaching for the private rank table — would put core's internals in
    another distribution's import list to save a three-line function.
    """
    return max(permissions, key=_PERMISSION_RANK.__getitem__, default=Permission.NONE)


def parse_permission(raw: str | None) -> Permission:
    """A stored ``permission`` string as a :class:`Permission`, defaulting to ``READ``.

    The field is an open set, so an unrecognised value must degrade to the *least* privilege that
    still explains why the row exists, never to ``WRITE`` and never to an exception on a read
    path.
    """
    return Permission.WRITE if raw == Permission.WRITE.value else Permission.READ
