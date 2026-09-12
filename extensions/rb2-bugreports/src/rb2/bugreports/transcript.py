"""The consented transcript: what a delivery may read of a conversation, and only then.

Reads the authoritative event log (core tables — an extension may read them, never write them)
and folds each turn to its user text and assistant text. Owner-scoped like the filing route: a
conversation the filer does not own, or one that was erased, yields nothing — the route already
404'd such a report before any delivery ran, so this is defence in depth, not the gate.
"""

from __future__ import annotations

from typing import Any

from rb2.core.events import USER_MESSAGE_EVENT, assistant_text_from_events
from rb2.core.store import owned_by
from rb2.history.tables import AGUI_EVENTS, CONVERSATIONS
from rb2.ext.record import AGUI_EVENTS, CONVERSATIONS, USER_MESSAGE_EVENT, assistant_text_from_events, owned_by

from .delivery import Transcript, TranscriptTurn

#: How much of a conversation a delivery sees by default: the tail, not the whole.
DEFAULT_MAX_TURNS = 10


def _read(
    view: ReadView, tenant_id: str, conversation_id: str, user_id: str | None, *, allow_null_owner: bool
) -> tuple[dict | None, list[dict[str, Any]]]:
    row = view.get(CONVERSATIONS, (tenant_id, conversation_id))
    if row is None or row.get("status") == "deleted":
        return None, []
    if not owned_by(row.get("user_id"), user_id, allow_null_owner=allow_null_owner):
        return None, []
    return row, [value for _, value in view.prefix(AGUI_EVENTS, tenant_id, conversation_id)]


def _fold(rows: list[dict[str, Any]], max_turns: int) -> tuple[TranscriptTurn, ...]:
    turns: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        turns.setdefault(row["turn_index"], []).append(row["event"])
    folded: list[TranscriptTurn] = []
    for events in list(turns.values())[-max_turns:]:
        user: str | None = None
        for event in events:
            if event.get("type") == "CUSTOM" and event.get("name") == USER_MESSAGE_EVENT:
                content = (event.get("value") or {}).get("content")
                if isinstance(content, str) and content:
                    user = content
        assistant = assistant_text_from_events(events) or None
        if user or assistant:
            folded.append(TranscriptTurn(user=user, assistant=assistant))
    return tuple(folded)


async def load_transcript(
    db: Database,
    tenant_id: str,
    conversation_id: str,
    user_id: str | None,
    *,
    max_turns: int = DEFAULT_MAX_TURNS,
    allow_null_owner: bool = False,
) -> Transcript | None:
    """The last ``max_turns`` turns of an owned, live conversation as text; ``None`` otherwise."""

    def _in(view: ReadView) -> Transcript | None:
        row, rows = _read(view, tenant_id, conversation_id, user_id, allow_null_owner=allow_null_owner)
        if row is None:
            return None
        return Transcript(conversation_id=conversation_id, title=row.get("title"), turns=_fold(rows, max_turns))

    return await db.aread(_in)
