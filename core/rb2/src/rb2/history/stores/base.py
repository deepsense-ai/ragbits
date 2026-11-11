"""The single history store + the codec contract.

All SDKs persist into the same two tables: ``core/messages`` (one native item/message per row —
common typed fields + lossless ``native`` dict + SDK-specific ``extras``) and ``core/turns`` (one
row per agent run, failed runs included). ``HistoryStore`` owns every write; the per-SDK modules
contribute only a *codec* — a pure function mapping a native dict to a row dict — plus thin,
SDK-named wrappers. Adding an SDK is therefore a Python-only change: write the codec, subclass
``HistoryStore`` with the ``sdk`` name; no DDL.

Row dict produced by a codec (all keys optional except ``native``):
``{"native": dict, "native_id": str|None, "role": str|None, "provider": str|None, "model": str|None,
"text_content": str|None, "extras": dict|None}``.

Persisting a turn should happen inside ``store.turn(...)``: it opens ONE redb write transaction
(a crash persists the whole turn or nothing). redb has a single exclusive writer, so the whole
turn — reads and writes alike — is serialised against every other writer in the process; that is
what makes the last-key+1 sequence allocation in ``_next_seq`` / ``next_turn_index`` race-free
(it replaces the old Postgres ``FOR UPDATE`` row lock). The same transaction ends with the
turn's replication-outbox row (ADR 0027), derived from the writes it recorded.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime

from rb2.db import Context, Database, ReadView, WriteView

from ..pricing import price_calls
from ..tables import (
    CONVERSATIONS,
    CONVERSATIONS_BY_PARENT,
    CONVERSATIONS_BY_UPDATED,
    CORE,
    LLM_CALLS,
    MESSAGES,
    MESSAGES_BY_NATIVE_ID,
    TURNS,
    now_utc,
    to_us,
)


class ConversationErasedError(RuntimeError):
    """A turn tried to persist into a conversation erased mid-run.

    Erasure leaves a ``status='deleted'`` gravestone row precisely so this situation is
    detectable: an ``/agui`` run that loaded the conversation before the delete landed must
    not resurrect it when it persists after. Callers drop the turn's persistence (the user
    deleted the conversation — losing that turn is the intended outcome)."""


class ConversationOwnershipError(RuntimeError):
    """A turn tried to persist into a conversation it is no longer authorized to write.

    The serve layer authorizes a run at stream *start*; this is the backstop at stream *end*,
    inside the write transaction, for the window in between. Two things can change inside it: a
    run whose thread_id didn't exist at pre-check time can find it created (and owned) by someone
    else, and a write share the run was authorized under can be revoked mid-stream. Without the
    re-check, the late persist would silently append its events into a conversation the writer
    may not touch. Callers drop the turn's persistence, like :class:`ConversationErasedError`."""


def accepted_parent(
    view: ReadView, tenant_id: str, conversation_id: str, parent_conversation_id: object, user_id: str | None
) -> str | None:
    """The parent a new conversation may name, or ``None`` (ADR 0261).

    A client names the parent; core takes it only when it is a live conversation of the same tenant
    (the key carries the tenant), owned by the very ``user_id`` the new conversation will be — the
    owner its first turn was authorized against — and not the conversation itself. Anything else is
    ignored rather than refused: a stale or foreign id leaves a top-level conversation, never an
    error, and never says whether a stranger's conversation exists."""
    if not isinstance(parent_conversation_id, str) or not parent_conversation_id:
        return None
    if parent_conversation_id == conversation_id:
        return None
    row = view.get(CONVERSATIONS, (tenant_id, parent_conversation_id))
    if row is None or row["status"] == "deleted" or row.get("user_id") != user_id:
        return None
    return parent_conversation_id


def strip_nones(d: dict) -> dict | None:
    """Drop None values; return None instead of an empty dict (keeps `extras` absent when empty)."""
    out = {k: v for k, v in d.items() if v is not None}
    return out or None


class HistoryStore:
    """Shared persistence for every SDK. Subclasses set ``sdk`` and wrap ``_append_message_rows``
    with their codec; everything else (conversations, turns, llm_calls, loading) is inherited.

    Methods open their own short transaction unless called inside :meth:`turn`, whose open write
    view is stashed on the instance and picked up ambiently — the same "one connection, one turn
    at a time" contract the psycopg version had. A store instance must not be shared by two
    concurrent turns."""

    sdk: str = ""

    def __init__(self, db: Database) -> None:
        self.db = db
        self._txn: WriteView | None = None

    # --- transaction plumbing ------------------------------------------------------------------

    @contextmanager
    def _write(self, tenant_id: str, conversation_id: str) -> Iterator[WriteView]:
        """The ambient turn transaction if one is open, else a fresh short write transaction —
        a ``change`` of the named conversation, so its outbox envelope carries the scope
        (ADR 0033)."""
        if self._txn is not None:
            yield self._txn
        else:
            with self.db.write_sync(CORE.module_id, replicate=Context(tenant_id, conversation_id)) as txn:
                yield txn

    @contextmanager
    def _view(self) -> Iterator[ReadView]:
        """Read access: the ambient write view (sees the turn's own writes) or a read snapshot."""
        if self._txn is not None:
            yield self._txn
        else:
            with self.db.read() as view:
                yield view

    def _touch_row(
        self, txn: WriteView, tenant_id: str, conversation_id: str, *, activity_at: datetime | None = None, **updates
    ) -> dict | None:
        """THE single maintainer of ``conversations_by_updated``: apply ``updates`` to the
        conversation row, bump ``updated_at``, and move the index entry. Every mutation that
        bumps activity goes through here so the index cannot drift. Returns the new row."""
        row = txn.get(CONVERSATIONS, (tenant_id, conversation_id))
        if row is None:
            return None
        old_us = to_us(row["updated_at"])
        now = activity_at if activity_at is not None else now_utc()
        row.update(updates)
        row["updated_at"] = now
        txn.delete(CONVERSATIONS_BY_UPDATED, (tenant_id, old_us, conversation_id))
        txn.put(CONVERSATIONS_BY_UPDATED, (tenant_id, to_us(now), conversation_id), {})
        txn.put(CONVERSATIONS, (tenant_id, conversation_id), row)
        return row

    # --- conversation registry ---------------------------------------------------------------

    def _ensure_conversation_in(
        self,
        txn: WriteView,
        tenant_id: str,
        conversation_id: str,
        *,
        title: str | None = None,
        user_id: str | None = None,
        agent_id: str | None = None,
        metadata: dict | None = None,
        channel: str | None = None,
        parent_conversation_id: str | None = None,
    ) -> dict:
        """Register the conversation if missing. Identity is set on first insert only — never
        overwritten on later turns (the old ``ON CONFLICT DO NOTHING``).

        ``parent_conversation_id`` is the conversation this one was started from (ADR 0261), kept
        only when :func:`accepted_parent` takes it — judged here, inside the inserting transaction,
        so a parent erased since the turn began is not named — and indexed in
        ``conversations_by_parent``. Like the owner it is never changed afterwards.

        ``channel`` is the id of the channel the conversation was *started* through (``"web"``,
        ``"slack"`` — ADR 0034): the first turn's channel, kept on the row like ``sdk`` so a listing
        can say where a conversation came from without opening its turns. Later turns may arrive
        through another channel; each turn's own row keeps its own. ``None`` on rows written before
        the field existed and on rows created by a runner, so readers use ``row.get("channel")``."""
        row = txn.get(CONVERSATIONS, (tenant_id, conversation_id))
        if row is not None:
            return row
        now = now_utc()
        parent = accepted_parent(txn, tenant_id, conversation_id, parent_conversation_id, user_id)
        row = {
            "sdk": self.sdk,
            "user_id": user_id,
            "agent_id": agent_id,
            "channel": channel,
            "status": "active",
            "title": title,
            "provider_session_id": None,
            "metadata": metadata,
            "parent_conversation_id": parent,
            "created_at": now,
            "updated_at": now,
        }
        txn.put(CONVERSATIONS, (tenant_id, conversation_id), row)
        txn.put(CONVERSATIONS_BY_UPDATED, (tenant_id, to_us(now), conversation_id), {})
        if parent is not None:
            txn.put(CONVERSATIONS_BY_PARENT, (tenant_id, parent, conversation_id), {})
        return row

    def ensure_conversation(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        title: str | None = None,
        user_id: str | None = None,
        agent_id: str | None = None,
        metadata: dict | None = None,
        channel: str | None = None,
        parent_conversation_id: str | None = None,
    ) -> None:
        with self._write(tenant_id, conversation_id) as txn:
            self._ensure_conversation_in(
                txn,
                tenant_id,
                conversation_id,
                title=title,
                user_id=user_id,
                agent_id=agent_id,
                metadata=metadata,
                channel=channel,
                parent_conversation_id=parent_conversation_id,
            )

    @contextmanager
    def import_conversation(
        self,
        txn: WriteView,
        tenant_id: str,
        conversation_id: str,
        *,
        created_at: datetime,
        updated_at: datetime,
        user_id: str,
        title: str | None = None,
        agent_id: str | None = None,
        metadata: dict | None = None,
    ) -> Iterator[WriteView]:
        """Populate a new historical conversation in a caller-owned transaction.

        Store methods share this view; no nested transaction is opened. On success,
        restore the supplied activity time and its index after all history writes.
        Existing rows (including gravestones) are refused. The caller must hold
        conversation admission and abort the transaction on any exception. Never
        await in this context. Redaction and source validation belong before it.
        """
        if self._txn is not None:
            raise RuntimeError("import_conversation() cannot nest")
        for timestamp in (created_at, updated_at):
            if timestamp.tzinfo is None or timestamp.utcoffset() is None:
                raise ValueError("Historical timestamps must include a timezone")
        if updated_at < created_at:
            raise ValueError("Historical activity cannot precede creation")
        if not user_id:
            raise ValueError("Historical conversations require an explicit owner")
        if txn.get(CONVERSATIONS, (tenant_id, conversation_id)) is not None:
            raise ValueError("Historical import cannot overwrite an existing conversation")
        self._txn = txn
        try:
            self._ensure_conversation_in(
                txn, tenant_id, conversation_id, user_id=user_id, title=title, agent_id=agent_id, metadata=metadata
            )
            yield txn
            self._touch_row(txn, tenant_id, conversation_id, activity_at=updated_at, created_at=created_at)
        finally:
            self._txn = None

    def set_status(self, tenant_id: str, conversation_id: str, status: str) -> None:
        """Update the conversation lifecycle status (active | completed | error | abandoned).

        A ``deleted`` gravestone is terminal — no status write may revive it."""
        with self._write(tenant_id, conversation_id) as txn:
            row = txn.get(CONVERSATIONS, (tenant_id, conversation_id))
            if row is None or row["status"] == "deleted":
                return
            self._touch_row(txn, tenant_id, conversation_id, status=status)

    @contextmanager
    def turn(
        self,
        tenant_id: str,
        conversation_id: str,
        *,
        owner_user_id: str | None = None,
        channel: str | None = None,
        parent_conversation_id: str | None = None,
    ) -> Iterator[WriteView]:
        """Atomic persistence unit for one agent turn: ONE write transaction.

        All of the turn's writes (messages + usage + llm_calls + session id + extension
        ``in_commit`` hooks) commit together — a crash or raise mid-persist leaves no
        half-recorded turn. redb's exclusive writer serialises concurrent turns process-wide,
        making the last-key+1 seq/turn_index allocation safe.

        The conversation row is created if missing (identity fields stay untouched when it
        exists); ``owner_user_id``, ``channel`` — the channel this turn came through, which
        becomes the conversation's — and ``parent_conversation_id`` (ADR 0261) are only ever
        applied on that first insert.

        An erased conversation (``status='deleted'`` gravestone) raises
        :class:`ConversationErasedError` instead of yielding — a run that was already streaming
        when the delete landed must not resurrect the conversation by persisting afterwards.

        ``owner_user_id`` is **the owner this turn was authorized against**, not the person
        writing it — a write-shared conversation is legitimately continued by someone who is not
        its owner. If the row's owner no longer matches, :class:`ConversationOwnershipError` is
        raised (the caller's authorization ran before the stream; this closes the window).
        ``owner_user_id=None`` callers (runners, retention — no principal in play) skip the
        check, and a None row owner passes any caller: the routes already enforce the
        auth-disabled visibility rule for ownerless rows before a run ever starts.

        Yields the open :class:`WriteView`; it is also stashed so store methods called inside
        pick it up ambiently. Never ``await`` while this is open.

        The view carries a change journal: every write to a replicating table — by this store,
        by the caller through the yielded view, or by an extension through ``txn.scoped(...)`` —
        is recorded, and the last write of the transaction is one ``core/replication_outbox``
        row of kind ``turn`` holding them all (ADR 0027, ADR 0033 — the database's
        installed outbox writer puts it before commit, :mod:`rb2.history.replication`). A
        turn that raises never reaches that write, so an aborted turn queues nothing.
        """
        if self._txn is not None:
            raise RuntimeError("turn() cannot nest — one turn transaction per store at a time")
        context = Context(tenant_id, conversation_id, kind="turn")
        with self.db.write_sync(CORE.module_id, replicate=context) as txn:
            with self.turn_in(
                txn,
                tenant_id,
                conversation_id,
                owner_user_id=owner_user_id,
                channel=channel,
                parent_conversation_id=parent_conversation_id,
            ):
                yield txn

    @contextmanager
    def turn_in(
        self,
        txn: WriteView,
        tenant_id: str,
        conversation_id: str,
        *,
        owner_user_id: str | None = None,
        channel: str | None = None,
        parent_conversation_id: str | None = None,
    ) -> Iterator[WriteView]:
        """The body of :meth:`turn` against a transaction the *caller* already opened.

        Same guards, same ambient stashing, no transaction of its own — for a writer that must
        put the turn and something else of its own into one commit. The host's commit pipeline is
        that writer (ADR 0127 §4 step 5): the turn and the durable ``committed`` row are written
        through :func:`~rb2.history.host_schema.commit_once`'s single transaction, so the turn
        cannot land without its outcome and the outcome cannot claim a turn that did not land.

        The caller owns the transaction's scope, module and journal context, and must abort it on
        any exception — the erased and ownership refusals below raise *into* the caller's
        transaction rather than committing a partial turn.
        """
        if self._txn is not None:
            raise RuntimeError("turn_in() cannot nest — one turn transaction per store at a time")
        self._txn = txn
        try:
            row = self._ensure_conversation_in(
                txn,
                tenant_id,
                conversation_id,
                user_id=owner_user_id,
                channel=channel,
                parent_conversation_id=parent_conversation_id,
            )
            if row["status"] == "deleted":
                raise ConversationErasedError(
                    f"conversation {conversation_id!r} was erased — refusing to persist into it"
                )
            if owner_user_id is not None and row["user_id"] is not None and row["user_id"] != owner_user_id:
                raise ConversationOwnershipError(
                    f"conversation {conversation_id!r} belongs to another user — refusing to persist into it"
                )
            yield txn
        finally:
            self._txn = None

    # --- writes --------------------------------------------------------------------------------

    def _append_message_rows(
        self,
        tenant_id: str,
        conversation_id: str,
        turn_index: int,
        rows: list[dict],
        agent_ids: list[str | None] | None = None,
        sdk_version: str | None = None,
    ) -> int:
        """Append codec-produced rows to ``messages``. Returns how many rows were actually written.

        Idempotent on ``native_id``: a re-persisted native message is skipped (get-before-put on
        the ``messages_by_native_id`` index — safe under the exclusive writer), so retries and
        double ``record()`` calls never double-count; skipped rows leave a gap in ``seq``, which
        only orders. Call under ``store.turn(...)``.
        """
        from ..blobs import extract_blob_refs, record_blob_refs

        agents = agent_ids or [None] * len(rows)
        written = 0
        with self._write(tenant_id, conversation_id) as txn:
            seq = self._next_seq_in(txn, tenant_id, conversation_id)
            now = now_utc()
            mentioned: set[str] = set()
            for row, agent_id in zip(rows, agents):
                native_id = row.get("native_id")
                if native_id is not None:
                    index_key = (tenant_id, conversation_id, native_id)
                    if txn.get(MESSAGES_BY_NATIVE_ID, index_key) is not None:
                        continue
                    txn.put(MESSAGES_BY_NATIVE_ID, index_key, {"seq": seq})
                txn.put(
                    MESSAGES,
                    (tenant_id, conversation_id, seq),
                    {
                        "turn_index": turn_index,
                        "sdk": self.sdk,
                        "sdk_version": sdk_version,
                        "agent_id": agent_id,
                        "role": row.get("role"),
                        "provider": row.get("provider"),
                        "model": row.get("model"),
                        "native_id": native_id,
                        "text_content": row.get("text_content"),
                        "native": row["native"],
                        "extras": row.get("extras"),
                        "created_at": now,
                    },
                )
                seq += 1
                written += 1
                mentioned |= extract_blob_refs(row["native"])
            if mentioned:
                # Mentions keep the blob GC's reference index complete without transcript scans;
                # they never grant download access (see record_blob_refs).
                record_blob_refs(txn, tenant_id, conversation_id, mentioned, link=False)
            self._touch_row(txn, tenant_id, conversation_id)
        return written

    def _append_turn(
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
        """Append one per-turn row. A failed turn is recorded too: pass
        ``usage={"status": "error", "error": ..., "latency_ms": ...}``.

        ``actor_user_id`` is who drove the turn — an explicit keyword rather than a ``usage`` key
        on purpose: everything in ``usage`` is also stored verbatim in ``raw``, which the erase
        tombstone nulls, so routing an identity through it would leave the same fact scrubbed in
        one column and intact in another. Callers with no principal (the runners) leave it None.
        ``channel`` is the id of the channel that admitted the turn (ADR 0034) — absent on rows
        written before it existed and on runner turns, so readers use ``row.get("channel")``.
        """
        with self._write(tenant_id, conversation_id) as txn:
            last = txn.last(TURNS, tenant_id, conversation_id, turn_index)
            sub = (last[0][3] + 1) if last is not None else 0
            txn.put(
                TURNS,
                (tenant_id, conversation_id, turn_index, sub),
                {
                    "sdk": self.sdk,
                    "provider": provider,
                    "model": model,
                    "input_tokens": usage.get("input_tokens") or 0,
                    "output_tokens": usage.get("output_tokens") or 0,
                    "total_tokens": usage.get("total_tokens"),
                    "cached_tokens": usage.get("cached_tokens"),
                    "tool_calls": usage.get("tool_calls"),
                    "latency_ms": usage.get("latency_ms"),
                    "status": usage.get("status", "ok"),
                    "error": usage.get("error"),
                    "raw": usage,
                    "actor_user_id": actor_user_id,
                    "channel": channel,
                    "created_at": now_utc(),
                },
            )

    def append_llm_calls(self, tenant_id: str, conversation_id: str, turn_index: int, calls: list[dict]) -> None:
        """Append per-model-call usage rows (the fine-grain complement of the per-turn row).

        ``calls`` entries are already normalised by the runner's extractor to billing semantics:
        ``input_tokens`` excludes cache reads, ``cached_tokens`` = cache-read input,
        ``cache_write_tokens`` = cache-creation input where reported; ``reported_cost_usd`` is the
        framework's own figure for the call, where it has one.

        This is where a call is priced — once, now, and never again on a read (ADR 0124):
        :func:`~rb2.history.pricing.price_calls` stamps ``cost_usd`` and ``price_ref`` from the
        registry in force at this instant, or from the reported figure, or leaves both ``None``.
        """
        now = now_utc()
        rows = [
            {
                "sdk": self.sdk,
                "provider": call.get("provider"),
                "model": call.get("model"),
                "agent_id": call.get("agent_id"),
                "provider_response_id": call.get("provider_response_id"),
                "input_tokens": call.get("input_tokens") or 0,
                "output_tokens": call.get("output_tokens") or 0,
                "cached_tokens": call.get("cached_tokens"),
                "cache_write_tokens": call.get("cache_write_tokens"),
                "reported_cost_usd": call.get("reported_cost_usd"),
                "raw": call.get("raw"),
                "purpose": call.get("purpose"),
                "at": call.get("at"),
                "duration_ms": call.get("duration_ms"),
                "created_at": now,
            }
            for call in calls
        ]
        stamps = price_calls(rows)
        with self._write(tenant_id, conversation_id) as txn:
            # A later append to an already-committed turn continues after its last row.
            last = txn.last(LLM_CALLS, tenant_id, conversation_id, turn_index)
            start = (last[0][3] + 1) if last is not None else 0
            for offset, (row, (cost_usd, price_ref)) in enumerate(zip(rows, stamps, strict=True)):
                txn.put(
                    LLM_CALLS,
                    (tenant_id, conversation_id, turn_index, start + offset),
                    {**row, "cost_usd": cost_usd, "price_ref": price_ref},
                )

    def llm_calls(self, tenant_id: str, conversation_id: str) -> list[dict]:
        """Every ``llm_calls`` row of one conversation in key order, with its turn and call index."""
        with self._view() as view:
            rows = view.prefix(LLM_CALLS, tenant_id, conversation_id)
        return self._llm_call_rows(rows)

    @staticmethod
    def _llm_call_rows(rows: list[tuple[tuple, dict]]) -> list[dict]:
        return [{**row, "turn_index": key[2], "call_index": key[3]} for key, row in rows]

    # --- sequencing ------------------------------------------------------------------------------

    def _next_seq_in(self, txn: WriteView, tenant_id: str, conversation_id: str) -> int:
        last = txn.last(MESSAGES, tenant_id, conversation_id)
        return (last[0][2] + 1) if last is not None else 0

    def _next_seq(self, tenant_id: str, conversation_id: str) -> int:
        """Next monotonic message sequence within the conversation (append-only => last key + 1).

        Only safe inside ``turn()`` (or another external serialisation)."""
        with self._view() as view:
            last = view.last(MESSAGES, tenant_id, conversation_id)
        return (last[0][2] + 1) if last is not None else 0

    def next_turn_index(self, tenant_id: str, conversation_id: str) -> int:
        """Next turn index for the conversation (one per agent run). Safe inside ``turn()``."""
        with self._view() as view:
            last = view.last(MESSAGES, tenant_id, conversation_id)
        return (last[1]["turn_index"] + 1) if last is not None else 0

    # --- reads -----------------------------------------------------------------------------------

    def load_native(self, tenant_id: str, conversation_id: str) -> list[dict]:
        """The conversation's native payloads, ordered — this is what SDK replay consumes."""
        with self._view() as view:
            rows = view.prefix(MESSAGES, tenant_id, conversation_id)
        return [row["native"] for _, row in rows]

    def load_transcript(self, tenant_id: str, conversation_id: str) -> list[dict]:
        """Normalised transcript rows for display/audit."""
        with self._view() as view:
            rows = view.prefix(MESSAGES, tenant_id, conversation_id)
        return [
            {
                "seq": key[2],
                "turn_index": row["turn_index"],
                "role": row.get("role"),
                "model": row.get("model"),
                "text_content": row.get("text_content"),
            }
            for key, row in rows
        ]

    # --- provider session handle -------------------------------------------------------------

    def set_provider_session_id(self, tenant_id: str, conversation_id: str, session_id: str) -> None:
        """Record the SDK-native session handle (used by SDKs that resume by id, e.g. Claude Agent SDK)."""
        with self._write(tenant_id, conversation_id) as txn:
            self._touch_row(txn, tenant_id, conversation_id, provider_session_id=session_id)

    def get_provider_session_id(self, tenant_id: str, conversation_id: str) -> str | None:
        with self._view() as view:
            row = view.get(CONVERSATIONS, (tenant_id, conversation_id))
        return row.get("provider_session_id") if row else None

    def touch(self, tenant_id: str, conversation_id: str) -> None:
        with self._write(tenant_id, conversation_id) as txn:
            self._touch_row(txn, tenant_id, conversation_id)


def list_conversations(db: Database, tenant_id: str) -> list[dict]:
    """All conversations for a tenant, oldest first (across every SDK)."""
    with db.read() as view:
        rows = view.prefix(CONVERSATIONS, tenant_id)
    out: list[dict] = [
        {
            "conversation_id": key[1],
            "sdk": row.get("sdk"),
            "channel": row.get("channel"),
            "title": row.get("title"),
            "provider_session_id": row.get("provider_session_id"),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        for key, row in rows
    ]
    out.sort(key=lambda r: r["created_at"])
    return out
