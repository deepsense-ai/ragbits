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
"""

from __future__ import annotations

from typing import Any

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
        tenant, session, project = self.tenant_id, key["session_id"], key["project_key"]
        subpath = key.get("subpath") or ""
        last = txn.last(CLAUDE_SESSIONS, tenant, session, project, subpath)
        seq = (last[0][4] + 1) if last is not None else 0
        for entry in entries:
            uuid = entry.get("uuid")
            if uuid is not None:
                uuid_key = (tenant, session, project, subpath, uuid)
                if txn.get(CLAUDE_SESSIONS_BY_UUID, uuid_key) is not None:
                    continue  # the SDK re-sent an entry; keep the first copy
                txn.put(CLAUDE_SESSIONS_BY_UUID, uuid_key, {})
            txn.put(
                CLAUDE_SESSIONS,
                (tenant, session, project, subpath, seq),
                {
                    "entry_uuid": uuid,
                    "entry": entry,
                    "conversation_id": self.conversation_id,
                    "created_at": now_utc(),
                },
            )
            seq += 1
        if self.conversation_id is not None:
            txn.put(CLAUDE_SESSIONS_BY_CONV, (tenant, self.conversation_id, session), {})

    def _load_in(self, view, key: dict[str, Any]) -> list[dict[str, Any]] | None:
        rows = view.prefix(
            CLAUDE_SESSIONS, self.tenant_id, key["session_id"], key["project_key"], key.get("subpath") or ""
        )
        if not rows:
            return None  # "never written" — the SDK treats None as no stored session
        return [row["entry"] for _, row in rows]

    def _list_subkeys_in(self, view, key: dict[str, Any]) -> list[str]:
        rows = view.prefix(CLAUDE_SESSIONS, self.tenant_id, key["session_id"], key["project_key"])
        return sorted({k[3] for k, _ in rows if k[3] != ""})
