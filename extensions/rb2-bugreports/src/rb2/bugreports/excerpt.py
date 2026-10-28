"""The excerpt of a report: the selected turns, copied into a conversation of their own (ADR 0185).

A report that selects turns (ADR 0180) must not share the conversation they came from. This module
copies the selected turns into a new, read-only conversation owned by the filer, and that copy is what
the reviewers are given. What the copy holds is decided by an :class:`ExcerptPolicy`, an **allowlist**:
an event, and each field of it, is copied only when the policy names it, so an event type an
application adds later is dropped until someone allows it. The preview the filer reviews before
sending is computed by the same :class:`ExcerptEvents` as the share, so what they consent to is what
leaves.

An excerpt cannot be continued, even by its owner: its ``sdk`` is :data:`EXCERPT_SDK`, which the
extension reserves (``Extension.reserved_sdks``). The runtime refuses a turn on a conversation pinned to
a reserved sdk before it looks up an adapter (``read_only``), and refuses to open with an agent
registered under one, so the name can never be served.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import textwrap
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import uuid4

from rb2.core.events import TOOL_DISPLAY_EVENT, USER_MESSAGE_EVENT, read_turn
from rb2.core.store import AguiStore, owned_by, redacted_events
from rb2.history.host_schema import HOST
from rb2.db import Context, Database

from .delivery import FiledReport
from .store import EXTENSION_ID, BugReportStore
from .transcript import TurnSelection, read_owned_log

logger = logging.getLogger(__name__)

#: The ``sdk`` and ``agent_id`` of an excerpt conversation. The extension reserves it, which is what
#: makes the excerpt read-only for everyone (module docstring). Chat analytics, which count one agent's
#: conversations, skip it as well.
EXCERPT_SDK = "ragbits.report_excerpt"

#: The conversation ``metadata`` key saying where an excerpt came from.
PROVENANCE_KEY = "ragbits_report_excerpt"

TITLE_PREFIX = "Report excerpt: "
UNTITLED = "Untitled conversation"
SUBJECT_CHARS = 60
#: What a failed run says in an excerpt that does not copy its error (:meth:`ExcerptPolicy.text_only`).
FAILED_RUN = "The run failed."
#: Who wrote a turn someone other than the owner typed (a write share, ADR 0017), in an excerpt that
#: does not name them. Without a name the chat reads the turn as the owner's, the filer's.
OTHER_AUTHOR = "Another participant"

#: Run lifecycle events: they frame a turn but say nothing, so a turn holding only these is empty.
_LIFECYCLE = frozenset({"RUN_STARTED", "RUN_FINISHED"})


class ExcerptError(Exception):
    """An excerpt that cannot be made: the source is not the filer's, or nothing of it survives the
    policy. The message is safe to log, not to show."""


@dataclass(frozen=True)
class ExcerptRule:
    """How one kind of event is copied.

    Attributes:
        keep: The fields copied; every other field is dropped.
        fixed: Fields written over the copy, whatever the source said.
        max_chars: String fields cut to this length.
        masked: Fields written with this value only where the source has them: the copy says the
            field was there, never what it said.
    """

    keep: tuple[str, ...]
    fixed: Mapping[str, Any] = field(default_factory=dict)
    max_chars: Mapping[str, int] = field(default_factory=dict)
    masked: Mapping[str, Any] = field(default_factory=dict)

    def apply(self, source: Mapping[str, Any]) -> dict[str, Any]:
        """The copy of ``source`` this rule allows."""
        shared = {name: source[name] for name in self.keep if name in source}
        for name, limit in self.max_chars.items():
            if isinstance(shared.get(name), str):
                shared[name] = shared[name][:limit]
        shared.update({name: copy.deepcopy(value) for name, value in self.masked.items() if name in source})
        shared.update(copy.deepcopy(dict(self.fixed)))
        return shared


@dataclass(frozen=True)
class ExcerptPolicy:
    """What an excerpt copies. Everything not listed here is dropped, unknown custom events included.

    Attributes:
        events: AG-UI event type to the rule that copies it.
        custom: ``CUSTOM`` event name to the rule that copies its ``value``.
    """

    events: Mapping[str, ExcerptRule]
    custom: Mapping[str, ExcerptRule]

    @classmethod
    def text_only(cls) -> ExcerptPolicy:
        """What the filer and the assistant said, and nothing about how: the user's message (its id and
        text only: no attachments, and a co-author named only as :data:`OTHER_AUTHOR`, so their turn
        does not read as the filer's), the assistant's text, and the run lifecycle. A run
        finishes as a bare success, so an interrupt (a pending confirmation, an escalation) cannot leave
        the replay waiting for an answer. A failed run ends in a bare failure, without its code or
        message: its ``RUN_ERROR`` is the run's only terminal event, and without it the replay would
        show the run still streaming."""
        return cls(
            events={
                "RUN_STARTED": ExcerptRule(keep=("threadId", "runId")),
                "RUN_FINISHED": ExcerptRule(keep=("threadId", "runId"), fixed={"outcome": {"type": "success"}}),
                "RUN_ERROR": ExcerptRule(keep=(), fixed={"message": FAILED_RUN}),
                "TEXT_MESSAGE_START": ExcerptRule(keep=("messageId", "role")),
                "TEXT_MESSAGE_CONTENT": ExcerptRule(keep=("messageId", "delta")),
                "TEXT_MESSAGE_END": ExcerptRule(keep=("messageId",)),
            },
            custom={
                USER_MESSAGE_EVENT: ExcerptRule(keep=("message_id", "content"), masked={"author_name": OTHER_AUTHOR})
            },
        )

    @classmethod
    def with_errors_and_tool_rows(cls) -> ExcerptPolicy:
        """:meth:`text_only` plus what helps triage: a failed run's code and its message, cut, and a tool
        call as a row without its arguments or result: the tool's name, the label the app shows for it
        and whether it failed. Reveals which tools ran. The label is the app's own text (ADR 0162): an
        app that derives it from a call's arguments should not use this preset."""
        base = cls.text_only()
        return base.allowing(
            events={
                "RUN_ERROR": ExcerptRule(keep=("message", "code"), max_chars={"message": 300}),
                "TOOL_CALL_START": ExcerptRule(keep=("toolCallId", "toolCallName")),
                "TOOL_CALL_END": ExcerptRule(keep=("toolCallId",)),
                "TOOL_CALL_RESULT": ExcerptRule(keep=("toolCallId", "messageId", "role"), fixed={"content": ""}),
            },
            custom={TOOL_DISPLAY_EVENT: ExcerptRule(keep=("toolCallId", "label", "failed"), max_chars={"label": 100})},
        )

    def allowing(
        self, *, events: Mapping[str, ExcerptRule] | None = None, custom: Mapping[str, ExcerptRule] | None = None
    ) -> ExcerptPolicy:
        """This policy plus the given rules (a rule for a name already listed replaces it): the explicit
        way an application extends what an excerpt copies."""
        return ExcerptPolicy(events={**self.events, **(events or {})}, custom={**self.custom, **(custom or {})})

    def copy_event(self, event: Mapping[str, Any], conversation_id: str) -> dict[str, Any] | None:
        """The event as the excerpt keeps it, or ``None`` when the policy does not allow it. The
        ``threadId`` of a run event names the excerpt."""
        kind = event.get("type")
        if not isinstance(kind, str):
            return None
        if kind == "CUSTOM":
            name = event.get("name")
            rule = self.custom.get(name) if isinstance(name, str) else None
            value = event.get("value")
            if rule is None or not isinstance(value, Mapping):
                return None
            return {"type": kind, "name": name, "value": rule.apply(value)}
        rule = self.events.get(kind)
        if rule is None:
            return None
        shared = rule.apply(event)
        if "threadId" in shared:
            shared["threadId"] = conversation_id
        return {"type": kind, **shared}


@dataclass(frozen=True)
class ExcerptTurn:
    """One turn of an excerpt: the run that made it, when it was written, and its events in stream order."""

    run_id: str | None
    created_at: datetime | None
    events: list[dict[str, Any]]

    def as_read(self, turn_index: int) -> dict[str, Any]:
        """The turn as ``GET /api/conversations/{id}`` answers it, folded by core's own code."""
        return read_turn(turn_index, self.events)


class ExcerptEvents:
    """The events of the selected turns as an excerpt records them. The one code path of the share and
    of the preview."""

    @staticmethod
    def of(
        rows: Iterable[Mapping[str, Any]],
        turn_indices: Sequence[int],
        conversation_id: str,
        policy: ExcerptPolicy,
    ) -> list[ExcerptTurn]:
        """The selected turns, in the order of ``turn_indices``, with only what ``policy`` allows.

        Credentials are scanned out of what is left (the log already is, ADR 0057; this makes the
        copy's safety not depend on it). This is CPU work: call it outside a write transaction.

        Args:
            rows: The source conversation's log rows: ``turn_index``, ``run_id``, ``created_at``, ``event``.
            turn_indices: The turns to copy, as :meth:`TurnSelection.resolve` returns them.
            conversation_id: The id of the excerpt conversation.
            policy: What may be copied.

        Returns:
            The turns that still say something after the filter.
        """
        wanted = set(turn_indices)
        by_turn: dict[int, list[Mapping[str, Any]]] = {index: [] for index in turn_indices}
        for row in rows:
            if row["turn_index"] in wanted:
                by_turn[row["turn_index"]].append(row)
        turns = [ExcerptEvents.turn(by_turn[index], conversation_id, policy) for index in turn_indices]
        return [turn for turn in turns if any(event.get("type") not in _LIFECYCLE for event in turn.events)]

    @staticmethod
    def turn(rows: Sequence[Mapping[str, Any]], conversation_id: str, policy: ExcerptPolicy) -> ExcerptTurn:
        """One turn's rows as the excerpt keeps them."""
        shared = (policy.copy_event(row["event"], conversation_id) for row in rows)
        return ExcerptTurn(
            run_id=next((row["run_id"] for row in rows if row.get("run_id")), None),
            created_at=rows[0].get("created_at") if rows else None,
            events=redacted_events([event for event in shared if event is not None], conversation_id),
        )

    @staticmethod
    async def preview(
        db: Database,
        tenant_id: str,
        conversation_id: str,
        user_id: str,
        message_ids: Sequence[str],
        policy: ExcerptPolicy,
        *,
        allow_null_owner: bool = False,
    ) -> list[dict[str, Any]] | None:
        """What an excerpt of ``message_ids`` would hold, in the shape of a conversation read; ``None``
        when ``user_id`` does not own a live conversation ``conversation_id``. Writes nothing.

        The excerpt's id is not known yet, so run events carry a placeholder thread id; the share
        differs from this in that and in nothing else.
        """
        found = await db.aread(
            lambda view: read_owned_log(view, tenant_id, conversation_id, user_id, allow_null_owner=allow_null_owner)
        )
        row, rows = found
        if row is None:
            return None
        indices = TurnSelection.resolve(rows, message_ids)
        turns = await asyncio.to_thread(ExcerptEvents.of, rows, indices, "excerpt", policy)
        return [turn.as_read(index) for index, turn in enumerate(turns)]


class ReportExcerptBuilder:
    """Copies the turns a report selects into a new conversation, in one transaction.

    The excerpt is the log of those turns and nothing else: it has no agent memory, it cannot be
    continued (:data:`EXCERPT_SDK`), and the source is not changed. The filer owns it, so they can see
    what was shared and delete it to take the share back. In the same transaction it is indexed under
    its report (:meth:`BugReportStore.record_excerpt_in`), so no excerpt exists unrecorded. Sharing it
    is the caller's.

    Its activity time is the source's, as of the write: retention measures a conversation's age from
    its last activity, so an excerpt dated by its own creation would keep the copied turns past the
    source's replay TTL. Dated by the source's, it is purged no later than the source's replay.

    Args:
        db: The Ragbits database.
        policy: What the excerpt may hold.
        title_prefix: Put before the source's title to name the excerpt.
    """

    def __init__(self, db: Database, policy: ExcerptPolicy | None = None, *, title_prefix: str = TITLE_PREFIX) -> None:
        self._db = db
        self.policy = policy or ExcerptPolicy.text_only()
        self._title_prefix = title_prefix

    async def build(self, report: FiledReport) -> str:
        """Create the excerpt of the turns that hold ``report.message_ids``.

        The turns are ``report.turn_indices``, the ones the selection resolved to when the report
        was filed, so a turn saved or resumed since is not added to what was checked then; a report
        built without them resolves ``message_ids`` against this read.

        Returns:
            The id of the excerpt conversation.

        Raises:
            ExcerptError: When the report has no selection, the source is not the filer's live
                conversation, a pinned turn is no longer in its log, or nothing selected survives
                the policy. Nothing is written.
        """
        if report.conversation_id is None or not report.message_ids:
            raise ExcerptError("an excerpt needs a conversation and at least one selected message")
        filer = report.filer
        row, rows = await self._db.aread(
            lambda view: read_owned_log(
                view, report.tenant_id, report.conversation_id, filer.user_id, allow_null_owner=filer.anonymous
            )
        )
        if row is None:
            raise ExcerptError("the source conversation is not the filer's")
        turn_indices = list(report.turn_indices) or TurnSelection.resolve(rows, report.message_ids)
        if not {row["turn_index"] for row in rows}.issuperset(turn_indices):
            raise ExcerptError("a selected turn is no longer in the source's log")
        excerpt_id = str(uuid4())
        turns = await asyncio.to_thread(ExcerptEvents.of, rows, turn_indices, excerpt_id, self.policy)
        if not turns:
            raise ExcerptError("the selected turns have nothing to share")
        metadata = {
            PROVENANCE_KEY: {
                "report_id": report.report_id,
                "source_conversation_id": report.conversation_id,
                "source_user_id": filer.user_id,
                "turns": turn_indices,
            }
        }
        title = f"{self._title_prefix}{ReportExcerptBuilder.subject(turns)}"
        await asyncio.to_thread(self._write, report, excerpt_id, turns, title, metadata)
        return excerpt_id

    @staticmethod
    def subject(turns: Sequence[ExcerptTurn]) -> str:
        """What names the excerpt: the first selected user message, shortened.

        Not the source's title: a conversation is titled from its first message, which the filer
        may not have selected, and the title would show it to the reviewers.
        """
        for turn in turns:
            content = (turn.as_read(0)["user"] or {}).get("content")
            if isinstance(content, str) and content.strip():
                text = " ".join(content.split())
                shortened = textwrap.shorten(text, width=SUBJECT_CHARS, placeholder="...")
                if shortened == "...":
                    # `shorten` breaks only at whitespace: a first word longer than the width (a URL,
                    # or text in a script written without spaces) would leave the placeholder alone.
                    shortened = text[: SUBJECT_CHARS - 3] + "..."
                return shortened
        return UNTITLED

    def _write(
        self, report: FiledReport, excerpt_id: str, turns: Sequence[ExcerptTurn], title: str, metadata: dict[str, Any]
    ) -> None:
        tenant = report.tenant_id
        store = AguiStore(self._db, sdk=EXCERPT_SDK)
        assert report.conversation_id is not None
        with self._db.write_sync(CORE.module_id, replicate=Context(tenant, excerpt_id)) as txn:
            # Read again under the writer: the source's log was read in an earlier transaction, and an
            # erase that committed since found no excerpt to ask about, so one made now would outlive it.
            source = txn.get(CONVERSATIONS, (tenant, report.conversation_id))
            if (
                source is None
                or source.get("status") == "deleted"
                or not owned_by(source.get("user_id"), report.filer.user_id, allow_null_owner=report.filer.anonymous)
            ):
                raise ExcerptError("the source conversation was erased while its excerpt was being made")
            # Dated by the source's last activity (class docstring), so retention never keeps the copy
            # longer than the source's replay; created at the same instant, since activity cannot precede it.
            active_at = source["updated_at"]
            with store.import_conversation(
                txn,
                tenant,
                excerpt_id,
                created_at=active_at,
                updated_at=active_at,
                user_id=report.filer.user_id,
                title=title,
                agent_id=EXCERPT_SDK,
                metadata=metadata,
            ):
                for index, turn in enumerate(turns):
                    store.append_events(
                        tenant,
                        excerpt_id,
                        index,
                        turn.run_id,
                        turn.events,
                        pre_redacted=True,
                        created_at=turn.created_at,
                    )
                BugReportStore.record_excerpt_in(
                    txn.scoped(EXTENSION_ID),
                    tenant,
                    report_id=report.report_id,
                    source_conversation_id=report.conversation_id,
                    excerpt_id=excerpt_id,
                )


__all__ = [
    "EXCERPT_SDK",
    "ExcerptError",
    "ExcerptEvents",
    "ExcerptPolicy",
    "ExcerptRule",
    "ExcerptTurn",
    "ReportExcerptBuilder",
]
