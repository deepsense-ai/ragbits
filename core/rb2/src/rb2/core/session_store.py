"""Embedded-database-backed Claude Agent SDK ``SessionStore``.

The SDK mirrors every session-transcript JSONL entry to this adapter (``options.session_store``)
and materializes ``options.resume`` from it, which makes Claude conversation memory durable and
machine-independent.

Entries are opaque pass-through JSON (the SDK's contract: round-tripping json.dumps/loads is the
only invariant). Appends dedup on the SDK's per-entry ``uuid`` where present. Rows are
tenant-scoped like everything else.

The SDK calls ``append``/``load`` from the event loop mid-run (~100ms cadence during a turn), so
each call runs one small write transaction on a worker thread. These writes are necessarily
OUTSIDE the turn's persist transaction — they happen while the agent is still streaming — which
is why ``_persist_turn`` keeps a compensating cleanup for dropped turns (see ``app.py``).

**Two stores, one append body.** :class:`RedbSessionStore` is the legacy in-process adapter: it
holds a :class:`~rb2.db.Database` and writes the durable table directly, and it stays selectable
until the legacy serving path is retired (ADR 0127 / T31). :class:`CheckpointSessionStore` is the
host-owned replacement a runtime with no database credential uses (ADR 0127 §0.8): the same SDK
surface over run-scoped ``checkpoint`` operations, whose rows are staged under the run's fence and
promoted into this very table by the commit. Both end up in the same rows through
:func:`append_session_entries_in`, which is the point of extracting it — dedup, ordering, subkeys
and session rotation are one implementation, so the two paths cannot drift.
"""

from __future__ import annotations

from typing import Any, Protocol

from rb2.db import Context, Database, WriteView

from rb2.history.tables import (
    CLAUDE_SESSIONS,
    CLAUDE_SESSIONS_BY_CONV,
    CLAUDE_SESSIONS_BY_UUID,
    CORE,
    now_utc,
)


def delete_sessions(txn: WriteView, tenant_id: str, session_ids: set[str]) -> int:
    """Remove every entry (and index row) of the given session ids — the erasure/compensating
    sweep. Keys put ``session_id`` right after tenant, so each id is one prefix delete."""
    removed = 0
    for session_id in session_ids:
        rows = txn.prefix(CLAUDE_SESSIONS, tenant_id, session_id)
        removed += txn.delete_prefix(CLAUDE_SESSIONS, tenant_id, session_id)
        txn.delete_prefix(CLAUDE_SESSIONS_BY_UUID, tenant_id, session_id)
        for _key, row in rows:
            if conv := row.get("conversation_id"):
                txn.delete(CLAUDE_SESSIONS_BY_CONV, (tenant_id, conv, session_id))
    return removed


def session_stream_key(key: dict[str, Any]) -> tuple[str, str, str]:
    """``(session_id, project_key, subpath)`` — the SDK's append stream, with the absent subpath
    normalised to ``""`` exactly once, here, so no caller has to remember which of the two
    spellings the table uses."""
    return str(key["session_id"]), str(key["project_key"]), str(key.get("subpath") or "")


def append_session_entries_in(
    txn: WriteView,
    tenant_id: str,
    conversation_id: str | None,
    key: dict[str, Any],
    entries: list[dict[str, Any]],
) -> int:
    """Append SDK transcript entries to ``core/claude_sessions``; returns how many rows landed.

    The one implementation of the four properties the Claude transcript depends on, shared by the
    legacy in-process store and by the host's promotion of staged checkpoints (T10) so the two
    paths cannot disagree about any of them:

    * **ordering** — ``entry_seq`` is last-key+1 within the stream, allocated inside the caller's
      write transaction (the exclusive writer is the serialisation);
    * **deduplication** — an entry whose ``uuid`` is already indexed is skipped and the *first*
      copy kept, because the SDK re-sends entries it has already handed over and a resume that
      replays the tail must not double them;
    * **subkeys** — a subagent's transcript is its own stream under the same session, keyed by
      ``subpath`` and numbered independently;
    * **session rotation** — a new ``session_id`` starts its own stream, and every id the
      conversation ever used is recorded in ``claude_sessions_by_conv`` so erasure sweeps the
      rotated ones too.
    """
    session, project, subpath = session_stream_key(key)
    last = txn.last(CLAUDE_SESSIONS, tenant_id, session, project, subpath)
    seq = (last[0][4] + 1) if last is not None else 0
    written = 0
    for entry in entries:
        uuid = entry.get("uuid")
        if uuid is not None:
            uuid_key = (tenant_id, session, project, subpath, uuid)
            if txn.get(CLAUDE_SESSIONS_BY_UUID, uuid_key) is not None:
                continue  # the SDK re-sent an entry; keep the first copy
            txn.put(CLAUDE_SESSIONS_BY_UUID, uuid_key, {})
        txn.put(
            CLAUDE_SESSIONS,
            (tenant_id, session, project, subpath, seq),
            {
                "entry_uuid": uuid,
                "entry": entry,
                "conversation_id": conversation_id,
                "created_at": now_utc(),
            },
        )
        seq += 1
        written += 1
    if conversation_id is not None:
        txn.put(CLAUDE_SESSIONS_BY_CONV, (tenant_id, conversation_id, session), {})
    return written


def session_entries_in(view, tenant_id: str, key: dict[str, Any]) -> list[dict[str, Any]]:
    """The durable entries of one stream, in order — the read half of the append above."""
    session, project, subpath = session_stream_key(key)
    return [row["entry"] for _, row in view.prefix(CLAUDE_SESSIONS, tenant_id, session, project, subpath)]


def session_subpaths_in(view, tenant_id: str, key: dict[str, Any]) -> list[str]:
    """The durable subagent streams of one session, sorted; the main transcript is not one."""
    rows = view.prefix(CLAUDE_SESSIONS, tenant_id, str(key["session_id"]), str(key["project_key"]))
    return sorted({k[3] for k, _ in rows if k[3] != ""})


def session_ids_for_conversation(view, tenant_id: str, conversation_id: str) -> set[str]:
    """Every session id that ever wrote entries for this conversation (rotated ids included)."""
    return {key[2] for key, _ in view.prefix(CLAUDE_SESSIONS_BY_CONV, tenant_id, conversation_id)}


class RedbSessionStore:
    """Duck-typed ``claude_agent_sdk.SessionStore`` adapter over the ``core/claude_sessions``
    table.

    ``conversation_id`` tags every appended row with the conversation the session belongs to, so
    retention/erasure can sweep transcripts by conversation even if the SDK rotates session ids
    (``claude_sessions_by_conv``). ``None`` (a caller without one) degrades to the
    session-id-only sweep."""

    def __init__(self, db: Database, tenant_id: str, conversation_id: str | None = None) -> None:
        self.db = db
        self.tenant_id = tenant_id
        self.conversation_id = conversation_id

    async def append(self, key: dict[str, Any], entries: list[dict[str, Any]]) -> None:
        await self.db.awrite(
            lambda txn: self._append_in(txn, key, entries),
            CORE.module_id,
            replicate=Context(self.tenant_id, self.conversation_id),
        )

    async def load(self, key: dict[str, Any]) -> list[dict[str, Any]] | None:
        return await self.db.aread(lambda view: self._load_in(view, key))

    async def list_subkeys(self, key: dict[str, Any]) -> list[str]:
        """Subagent transcript subpaths for a session (lets resume materialize subagent files too)."""
        return await self.db.aread(lambda view: self._list_subkeys_in(view, key))

    # --- transaction bodies (run on a worker thread) ---------------------------------------------

    def _append_in(self, txn: WriteView, key: dict[str, Any], entries: list[dict[str, Any]]) -> None:
        append_session_entries_in(txn, self.tenant_id, self.conversation_id, key, entries)

    def _load_in(self, view, key: dict[str, Any]) -> list[dict[str, Any]] | None:
        entries = session_entries_in(view, self.tenant_id, key)
        # "never written" — the SDK treats None as no stored session, which is not the same
        # answer as an empty transcript.
        return entries or None

    def _list_subkeys_in(self, view, key: dict[str, Any]) -> list[str]:
        return session_subpaths_in(view, self.tenant_id, key)


#: The checkpoint ``kind`` the Claude transcript mirror stages under (ADR 0127 §0.8). The host's
#: promotion dispatches on it; it is repeated here rather than imported because
#: :mod:`rb2.host.checkpoints` is the layer above and this store must stay importable without it.
CLAUDE_SESSION_KIND = "claude_session"


class CheckpointAccess(Protocol):
    """The run-scoped slice of a :class:`~rb2.host.session.ConversationSession` this store needs.

    Three operations, all already fenced and revalidated by the host — a runtime holding one of
    these has no database handle, no tenant argument and no way to name another conversation.
    :class:`~rb2.host.session_client.ConversationSessionClient` satisfies it over the wire; an
    in-process host satisfies it with the session object itself.
    """

    async def checkpoint(self, entries: list) -> int: ...

    async def checkpoint_load(self, kind: str, key: dict) -> list: ...

    async def checkpoint_subkeys(self, kind: str, key: dict) -> list[str]: ...


class CheckpointSessionStore:
    """Duck-typed ``claude_agent_sdk.SessionStore`` over run-scoped checkpoint operations.

    The host-owned replacement for :class:`RedbSessionStore` (ADR 0127 §0.8): the SDK's contract is
    unchanged — opaque JSON entries in, the transcript back out, subagent subpaths enumerable — but
    nothing here holds a database, names a tenant or writes a durable row. An ``append`` stages
    entries under the run's ``(run_id, generation)`` fence; a commit promotes them into
    ``core/claude_sessions``; a run that never commits leaves them for the host's declared cleanup.

    ``load`` answers the conversation's **committed** transcript followed by this run's staged
    tail, which is what makes a resume *inside the same run* — the SDK re-reading what it has
    already written — see its own appends, while a resume in a *later* run sees only what the host
    actually committed. Neither can see another run's staged state: the fence is in the key.
    """

    def __init__(self, session: CheckpointAccess) -> None:
        self.session = session

    async def append(self, key: dict[str, Any], entries: list[dict[str, Any]]) -> None:
        if not entries:
            return
        staged = [{"kind": CLAUDE_SESSION_KIND, "key": dict(key), "entry": entry} for entry in entries]
        await self.session.checkpoint(staged)

    async def load(self, key: dict[str, Any]) -> list[dict[str, Any]] | None:
        entries = await self.session.checkpoint_load(CLAUDE_SESSION_KIND, dict(key))
        return list(entries) or None

    async def list_subkeys(self, key: dict[str, Any]) -> list[str]:
        return list(await self.session.checkpoint_subkeys(CLAUDE_SESSION_KIND, dict(key)))
