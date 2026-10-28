"""The delivery seam: where a filed report goes *after* it is stored.

The store is the record and stays here; a delivery is an outlet the application configures — a
GitHub issue, a chat message, an audit line — because which tracker a team uses is the team's
business, not the framework's. Deliveries run **inline after the row is committed**, one after
another in the order they were given, and each is best-effort:

* filing succeeds once the row is written — a delivery that raises is logged and the next one
  still runs, so a tracker outage never loses the user's report and never fails their request;
* there is no retry: a delivery that failed has failed, and the operator finds it in the log
  (decision 15 of the migration record — preserve each path's failure behaviour, no new queue);
* the order is the contract a later delivery can rely on — the chat message that names the issue
  the tracker just opened reads the issue's result from ``prior``.

A delivery sees the report as filed (:class:`FiledReport`), the filer as a principal, and — only
when the filer consented — the conversation's transcript (:class:`Transcript`). ``consent`` is the
whole gate: with ``include_conversation`` false the transcript argument is ``None`` and a delivery
has nothing to leak. The first :class:`DeliveryResult` carrying an ``external_ref`` is written
back to the row, so the console's Reports tab can link the tracker's copy.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from rb2.core.identity import Principal

logger = logging.getLogger("serve")

__all__ = [
    "BugReportDelivery",
    "ConversationUrl",
    "DeliveryResult",
    "FiledReport",
    "Transcript",
    "TranscriptTurn",
    "SHARED_CONVERSATION_ID",
    "deliver_report",
    "shared_conversation_id",
]


@dataclass(frozen=True)
class FiledReport:
    """A report as the store wrote it, plus who filed it. ``diagnostics`` is the allowlisted client
    context (never anything the client was not asked for); ``conversation_id`` is ``None`` for a
    report about the app itself. ``message_ids`` are the messages whose turns the filer chose to
    share (ADR 0180): empty means no selection, so consent covers the whole conversation; non-empty
    means it covers *only* those turns, and a delivery must not reach beyond them. ``turn_indices`` are
    the log turns that selection resolved to when the report was filed (ADR 0185): a delivery that
    reads the log again copies those, not whatever the ids resolve to by then."""

    tenant_id: str
    report_id: int
    kind: str
    description: str
    conversation_id: str | None
    message_id: str | None
    include_conversation: bool
    diagnostics: dict[str, Any] | None
    filer: Principal
    created_at: datetime
    message_ids: tuple[str, ...] = ()
    turn_indices: tuple[int, ...] = ()


@dataclass(frozen=True)
class TranscriptTurn:
    """One recorded turn: what the user said and what the assistant replied, as plain text."""

    user: str | None
    assistant: str | None


@dataclass(frozen=True)
class Transcript:
    """The consented excerpt of a conversation — its last ``max_turns`` turns, or, when the report
    selected messages, exactly the selected turns (empty when none resolves), text only. Built
    from the authoritative event log, which is already redacted (ADR 0057), never from client
    state. Tool calls, artifacts and agent memory are not in it. ``turn_indices`` are the log turns a
    selection resolved to (empty without one, or when none resolves)."""

    conversation_id: str
    title: str | None
    turns: tuple[TranscriptTurn, ...]
    turn_indices: tuple[int, ...] = ()

    @property
    def chars(self) -> int:
        """How many characters of text the turns hold."""
        return sum(len(turn.user or "") + len(turn.assistant or "") for turn in self.turns)

    def as_text(self) -> str:
        lines: list[str] = []
        for turn in self.turns:
            if turn.user:
                lines.append(f"User: {turn.user}")
            if turn.assistant:
                lines.append(f"Assistant: {turn.assistant}")
        return "\n".join(lines)


@dataclass(frozen=True)
class DeliveryResult:
    """What a delivery has to say back. ``external_ref`` is the tracker's handle (an issue URL);
    ``summary`` is a line for a later delivery to repeat ("Issue #12 opened")."""

    external_ref: str | None = None
    summary: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


#: The ``DeliveryResult.extra`` key a delivery sets to the id of the conversation it shared for this
#: report: the source for a whole-conversation share, or a copy an application made of the selection
#: (ADR 0180). It is what the route answers as ``shared_conversation_id``.
SHARED_CONVERSATION_ID = "shared_conversation_id"


class BugReportDelivery(Protocol):
    """One outlet for a filed report. ``transcript`` is ``None`` without consent; ``prior`` holds
    the results of the deliveries that ran before this one, in order (``None`` where one raised)."""

    async def __call__(
        self, report: FiledReport, transcript: Transcript | None, *, prior: Sequence[DeliveryResult | None]
    ) -> DeliveryResult | None: ...


#: How a delivery turns a conversation id into a URL a human can open — the application's, because
#: only it knows where its UI lives. ``None`` leaves links out.
ConversationUrl = Callable[[str], str]


async def deliver_report(
    deliveries: Sequence[BugReportDelivery], report: FiledReport, transcript: Transcript | None
) -> list[DeliveryResult | None]:
    """Run every delivery in order, best-effort, and return each one's result (``None`` for one
    that raised). Never raises: the report is already on record."""
    results: list[DeliveryResult | None] = []
    for delivery in deliveries:
        try:
            result = await delivery(report, transcript, prior=tuple(results))
        except Exception:
            logger.exception(
                "bug report delivery %r failed for report %s (conversation=%s)",
                delivery,
                report.report_id,
                report.conversation_id,
            )
            result = None
        results.append(result)
    return results


def first_external_ref(results: Sequence[DeliveryResult | None]) -> str | None:
    """The tracker handle the row records: the first delivery that produced one."""
    for result in results:
        if result is not None and result.external_ref:
            return result.external_ref
    return None


def shared_conversation_id(results: Sequence[DeliveryResult | None]) -> str | None:
    """The conversation a delivery shared for the report: the first non-empty
    ``extra["shared_conversation_id"]``, ``None`` when none shared one."""
    for result in results:
        value = result.extra.get(SHARED_CONVERSATION_ID) if result is not None else None
        if isinstance(value, str) and value:
            return value
    return None
