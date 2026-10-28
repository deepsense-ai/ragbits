"""The consented transcript: what a delivery may read of a conversation, and only then.

Reads the authoritative event log (core tables — an extension may read them, never write them)
and folds each turn to its user text and assistant text. Owner-scoped like the filing route: a
conversation the filer does not own, or one that was erased, yields nothing — the route already
404'd such a report before any delivery ran, so this is defence in depth, not the gate.

A report may select the turns it shares (ADR 0180). The selection is resolved here, from the log,
by :class:`TurnSelection`, and it *replaces* the tail rule: it is never truncated to
``max_turns``, and one that resolves to nothing yields an empty transcript, never the tail.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from rb2.core.events import USER_MESSAGE_EVENT, assistant_text_from_events
from rb2.core.store import owned_by
from rb2.history.tables import AGUI_EVENTS, CONVERSATIONS
from rb2.ext.record import AGUI_EVENTS, CONVERSATIONS, USER_MESSAGE_EVENT, assistant_text_from_events, owned_by

from .delivery import Transcript, TranscriptTurn

#: How much of a conversation a delivery sees by default: the tail, not the whole.
DEFAULT_MAX_TURNS = 10
#: The most text a selected excerpt may hold. Sized under a GitHub issue body (65,536 characters)
#: with room for the report's own description and metadata.
DEFAULT_MAX_TRANSCRIPT_CHARS = 50_000


def read_owned_log(
    view: ReadView, tenant_id: str, conversation_id: str, user_id: str | None, *, allow_null_owner: bool
) -> tuple[dict | None, list[dict[str, Any]]]:
    """The conversation row and its log rows (the stored values: ``turn_index``, ``run_id``,
    ``created_at``, ``event``) when ``user_id`` owns a live conversation; ``(None, [])`` otherwise."""
    row = view.get(CONVERSATIONS, (tenant_id, conversation_id))
    if row is None or row.get("status") == "deleted":
        return None, []
    if not owned_by(row.get("user_id"), user_id, allow_null_owner=allow_null_owner):
        return None, []
    return row, [value for _, value in view.prefix(AGUI_EVENTS, tenant_id, conversation_id)]


class TurnSelection:
    """Resolves the message ids a report selected to the turns that hold them.

    The turn is the unit a report shares: a reply without its question, or a question without its
    reply, says little to a reviewer. An id is a user message id (``ragbits.user_message``,
    ``value.message_id``) or an assistant message id (the ``messageId`` of a reply or reasoning
    event). An id the log does not hold selects nothing — it fails closed, because the lib does not
    reject unknown ids (ADR 0180).
    """

    @staticmethod
    def is_user_message(event: Mapping[str, Any]) -> bool:
        """Whether ``event`` is the user's message, which opens a turn."""
        return event.get("type") == "CUSTOM" and event.get("name") == USER_MESSAGE_EVENT

    @staticmethod
    def message_id(event: Mapping[str, Any]) -> str | None:
        """The id of the message ``event`` belongs to, or ``None`` when it carries none."""
        if TurnSelection.is_user_message(event):
            message_id = (event.get("value") or {}).get("message_id")
        else:
            message_id = event.get("messageId")
        return message_id if isinstance(message_id, str) and message_id else None

    @staticmethod
    def resolve(rows: Iterable[Mapping[str, Any]], message_ids: Sequence[str]) -> list[int]:
        """The ``turn_index`` of every log turn of the turns holding one of ``message_ids``, oldest
        first, no repeats.

        A turn is what the reader sees: the user's message and everything up to the next one. A
        run that waits for a confirmation or an answer is stored as two log turns, the second
        (the resumed run, which holds the reply) opening with no user message; it belongs to the
        turn before it, so selecting either selects both.

        Args:
            rows: The conversation's event log rows (``turn_index`` and ``event``).
            message_ids: The selected message ids, user or assistant. Unknown ids are ignored.
        """
        rows = list(rows)
        opens = {row["turn_index"] for row in rows if TurnSelection.is_user_message(row["event"])}
        turn_of: dict[int, int] = {}
        turn = 0
        for index in sorted({row["turn_index"] for row in rows}):
            turn += index in opens
            turn_of[index] = turn
        wanted = set(message_ids)
        chosen = {turn_of[row["turn_index"]] for row in rows if TurnSelection.message_id(row["event"]) in wanted}
        return sorted(index for index, turn in turn_of.items() if turn in chosen)


def _fold(
    rows: list[dict[str, Any]], max_turns: int, message_ids: Sequence[str] = ()
) -> tuple[tuple[TranscriptTurn, ...], tuple[int, ...]]:
    turns: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        turns.setdefault(row["turn_index"], []).append(row["event"])
    selected: list[int] = []
    if message_ids:
        # The selection replaces the tail rule: no `max_turns` cut, and nothing selected means
        # nothing shared. Falling back to the tail here would widen a partial consent.
        selected = TurnSelection.resolve(rows, message_ids)
        chosen = [turns[index] for index in selected]
    else:
        chosen = list(turns.values())[-max_turns:]
    folded: list[TranscriptTurn] = []
    for events in chosen:
        user: str | None = None
        for event in events:
            if TurnSelection.is_user_message(event):
                content = (event.get("value") or {}).get("content")
                if isinstance(content, str) and content:
                    user = content
        assistant = assistant_text_from_events(events) or None
        if user or assistant:
            folded.append(TranscriptTurn(user=user, assistant=assistant))
    return tuple(folded), tuple(selected)


async def load_transcript(
    db: Database,
    tenant_id: str,
    conversation_id: str,
    user_id: str | None,
    *,
    max_turns: int = DEFAULT_MAX_TURNS,
    allow_null_owner: bool = False,
    message_ids: Sequence[str] = (),
) -> Transcript | None:
    """The last ``max_turns`` turns of an owned, live conversation as text; ``None`` otherwise.

    With ``message_ids``, exactly the turns holding those messages instead — all of them, however
    many, and an empty transcript when none resolves (never the tail). Its ``turn_indices`` are the
    log turns they resolved to in this read, which a share pins (ADR 0185).
    """

    def _in(view: ReadView) -> Transcript | None:
        row, rows = read_owned_log(view, tenant_id, conversation_id, user_id, allow_null_owner=allow_null_owner)
        if row is None:
            return None
        turns, turn_indices = _fold(rows, max_turns, message_ids)
        return Transcript(
            conversation_id=conversation_id, title=row.get("title"), turns=turns, turn_indices=turn_indices
        )

    return await db.aread(_in)
