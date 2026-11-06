"""AG-UI event helpers shared by the adapters and the app.

The ``ragbits.*`` CUSTOM-event names emitted here are the reserved namespace of ADR 0001; the web
channel's fold (``channels/web/packages/agui/src/reducer.ts``, ADR 0003) is the spec for what the
backend may emit. ``ragbits.user_message`` is ours: it is never streamed to the client (the client
already displays its own input); it exists only in the stored event log so replay knows each turn's
user message.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from ag_ui.core import (
    ActivityDeltaEvent,
    ActivitySnapshotEvent,
    BaseEvent,
    CustomEvent,
    ResumeEntry,
    RunAgentInput,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
)

USER_MESSAGE_EVENT = "ragbits.user_message"
#: Log-only record of the interrupts a resume run answered — replay marks those cards decided.
RESUME_DECISIONS_EVENT = "ragbits.resume_decisions"
# Outbound produced file. AG-UI multimodal is input-only, so a file the agent hands back has no
# native protocol shape — it earns a ``ragbits.*`` name (ADR 0001, ADR 0011), generalizing the
# image-only ``ragbits.image`` precedent to any mime type.
ARTIFACT_EVENT = "ragbits.artifact"
DOCUMENT_SOURCE_EVENT = "ragbits.document_source"

# The ``activityType`` a multi-agent turn uses to render its subagents as a live, expandable card.
# ACTIVITY is a *native* AG-UI shape (no new ``ragbits.*`` name needed — ADR 0001), and the
# frontend already folds ACTIVITY_SNAPSHOT/ACTIVITY_DELTA into one item patched in place.
SUBAGENTS_ACTIVITY = "SUBAGENTS"

# How full the conversation's context is, against its budget (ADR 0157). Sent after every run and
# every compaction between runs, so the last one in the log is the gauge after a reload.
CONTEXT_USAGE_EVENT = "ragbits.context_usage"
# A compaction of the conversation's memory (ADR 0157): ``phase="started"`` while it runs, then
# ``phase="done"`` with the summary, which the chat shows as a divider above the next answer.
COMPACTION_EVENT = "ragbits.compaction"
# How to show a tool call (ADR 0162): a readable label, what the call was asked, whether it failed.
# AG-UI names a call by its function and carries its result as a bare string, with no failure flag.
TOOL_DISPLAY_EVENT = "ragbits.tool_display"


def new_id() -> str:
    return uuid.uuid4().hex


# The SDK mappers all flatten a tool result's content to display text; sharing one implementation
# keeps that rendering from forking between providers. The superset of content-part ``type``s the
# Claude ("text") and OpenAI ("output_text"/"text") mappers each produce.
_TOOL_RESULT_TEXT_TYPES = ("text", "output_text")


def flatten_tool_result(content: object) -> str:
    """Flatten a tool result's content (str | list of content parts | dict | None) to display text.

    Shared by the per-SDK AG-UI mappers so the same tool output can't render one way for one
    provider and differently for another. Falls back to a JSON dump for shapes with no text parts.
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") in _TOOL_RESULT_TEXT_TYPES]
        joined = "\n".join(p for p in parts if p)
        if joined:
            return joined
    return json.dumps(content, default=str)


def event_to_wire(event: BaseEvent) -> dict:
    """The exact JSON the SSE encoder puts on the wire (camelCase, nulls dropped) — what we store."""
    return json.loads(event.model_dump_json(by_alias=True, exclude_none=True))


def user_message_event(
    message_id: str,
    content: str,
    attachments: list[dict[str, Any]] | None = None,
    author: tuple[str, str | None] | None = None,
    speaker: dict[str, str] | None = None,
) -> CustomEvent:
    """Log-only record of the turn's user input (see module docstring).

    ``attachments`` carries any uploaded files as ``{name, mimeType, url, kind}`` references (the
    bytes live in the blob store, not the log — see ``serve.artifacts.dehydrate_attachments``), so
    replay can re-render the user's attachment chips.

    ``author`` is ``(user_id, display_name)`` — who typed this turn. A conversation shared with write
    access has more than one possible author (ADR 0017), so the record has to say which, or a
    replay would attribute everyone's turns to whoever is reading. Written only when known, and
    absent on every row predating write sharing, where "the owner" is the only possible answer — so
    the frontend treats a missing author as the owner rather than as unknown.

    ``speaker`` is who spoke a location's turn (ADR 0197) — ``{provider, subject, name?}``, the
    channel's names for a person who need not be anybody's account. Distinct from ``author``, which
    is always an account: a location's turns are all the location's, and the speaker says who said each.
    """
    value: dict[str, Any] = {"message_id": message_id, "content": content}
    if speaker:
        value["speaker"] = dict(speaker)
    if attachments:
        value["attachments"] = attachments
    if author is not None:
        author_user_id, author_name = author
        value["author_user_id"] = author_user_id
        if author_name:
            value["author_name"] = author_name
    return CustomEvent(name=USER_MESSAGE_EVENT, value=value)


def artifact_event(artifact_id: str, name: str, mime_type: str, url: str) -> CustomEvent:
    """``ragbits.artifact`` — a file the agent produced this turn.

    ``url`` points at the ``GET /blobs/{id}`` download endpoint; the bytes never ride the log.
    """
    return CustomEvent(name=ARTIFACT_EVENT, value={"id": artifact_id, "name": name, "mimeType": mime_type, "url": url})


def document_source_event(
    document_id: str,
    message_id: str,
    title: str,
    *,
    metadata: dict[str, Any] | None = None,
) -> CustomEvent:
    """A document used for one answer, loaded and displayed by the host when opened.

    ``message_id`` is the assistant message's AG-UI id. ``metadata`` contains only public
    locator details; the document's bytes and credentials never belong in this event.
    """
    for field, value in (("document_id", document_id), ("message_id", message_id), ("title", title)):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field} must be a non-empty string")
    value: dict[str, Any] = {"id": document_id, "messageId": message_id, "title": title}
    if metadata is not None:
        value["metadata"] = metadata
    return CustomEvent(name=DOCUMENT_SOURCE_EVENT, value=value)


def text_message(text: str, message_id: str | None = None) -> list[BaseEvent]:
    """A ready-made assistant text block as AG-UI events: START → one CONTENT → END.

    The companion to :class:`SubagentProgress` for the other half of ADR 0009: a served function
    that has a finished string to show (e.g. a structured result rendered to Markdown) yields these
    inline and the adapter forwards them verbatim. The whole text ships as one CONTENT delta — it
    renders as a normal assistant message, not token-by-token.

    Only the Pydantic adapter forwards function-yielded events today; on the Claude/OpenAI adapters
    these are silently dropped (ADR 0009).
    """
    mid = message_id or new_id()
    return [
        TextMessageStartEvent(message_id=mid, role="assistant"),
        TextMessageContentEvent(message_id=mid, delta=text),
        TextMessageEndEvent(message_id=mid),
    ]


def context_usage_event(*, used_tokens: int, budget_tokens: int, window_tokens: int, resolved: bool) -> CustomEvent:
    """``ragbits.context_usage`` — the context gauge. ``resolved=False``: the window is a guess."""
    return CustomEvent(
        name=CONTEXT_USAGE_EVENT,
        value={
            "used_tokens": used_tokens,
            "budget_tokens": budget_tokens,
            "window_tokens": window_tokens,
            "resolved": resolved,
        },
    )


def tool_display_event(
    tool_call_id: str,
    *,
    label: str | None = None,
    detail: str | None = None,
    failed: bool | None = None,
    parent_tool_call_id: str | None = None,
) -> CustomEvent:
    """``ragbits.tool_display`` for a call that has started; the parts left out keep what an earlier one said.

    ``parent_tool_call_id`` names the call this one runs under — a sub-agent's call under its
    delegation (ADR 0174).
    """
    value: dict[str, Any] = {"toolCallId": tool_call_id}
    if label is not None:
        value["label"] = label
    if detail is not None:
        value["detail"] = detail
    if failed is not None:
        value["failed"] = failed
    if parent_tool_call_id is not None:
        value["parentToolCallId"] = parent_tool_call_id
    return CustomEvent(name=TOOL_DISPLAY_EVENT, value=value)


def compaction_started_event(reason: str) -> CustomEvent:
    """``ragbits.compaction`` while a compaction runs; ``reason`` is ``auto`` or ``manual``."""
    return CustomEvent(name=COMPACTION_EVENT, value={"phase": "started", "reason": reason})


def compaction_event(
    *, reason: str, before_tokens: int, after_tokens: int, summary: str | None, prepared: bool
) -> CustomEvent:
    """``ragbits.compaction`` once memory was compacted.

    ``prepared``: it started from the summary prepared in the background — with no model call for an
    automatic compaction, with one folding in what that summary does not cover for a ``/compact``.
    """
    return CustomEvent(
        name=COMPACTION_EVENT,
        value={
            "phase": "done",
            "reason": reason,
            "before_tokens": before_tokens,
            "after_tokens": after_tokens,
            "summary": summary,
            "prepared": prepared,
        },
    )


def usage_event(usage_by_model: dict[str, dict[str, Any]]) -> CustomEvent:
    """``ragbits.usage`` — the frontend's per-model usage display.

    Values follow the ragbits ``MessageUsage`` shape:
    ``{n_requests, estimated_cost, prompt_tokens, completion_tokens, total_tokens}``.
    """
    return CustomEvent(name="ragbits.usage", value={"usage": usage_by_model})


def usage_by_model_from_calls(
    llm_calls: list[dict[str, Any]], total_cost_usd: float | None = None
) -> dict[str, dict[str, Any]]:
    """Aggregate normalised ``llm_calls`` rows into the per-model ``MessageUsage`` map.

    ``prompt_tokens`` re-adds cache reads (the UI shows what the prompt contained, not what was
    billed). A known turn-level cost is attributed to the single model when there is only one —
    with several models the split is unknowable here, so cost is omitted rather than guessed.
    """
    by_model: dict[str, dict[str, Any]] = {}
    for call in llm_calls:
        model = call.get("model") or "unknown"
        entry = by_model.setdefault(
            model, {"n_requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        )
        prompt = (call.get("input_tokens") or 0) + (call.get("cached_tokens") or 0)
        entry["n_requests"] += 1
        entry["prompt_tokens"] += prompt
        entry["completion_tokens"] += call.get("output_tokens") or 0
        entry["total_tokens"] += prompt + (call.get("output_tokens") or 0)
    if total_cost_usd is not None and len(by_model) == 1:
        next(iter(by_model.values()))["estimated_cost"] = total_cost_usd
    return by_model


@dataclass
class SubagentRow:
    """One subagent in the progress card: a live status plus an optional one-line summary and the
    structured ``detail`` shown when the reader expands the row."""

    id: str
    label: str
    status: str = "pending"  # pending | in_progress | completed | failed (the frontend glyph set)
    summary: str | None = None
    detail: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        # Always emit every key so ACTIVITY_DELTA "replace" ops have a path to target.
        return {
            "id": self.id,
            "label": self.label,
            "status": self.status,
            "summary": self.summary,
            "detail": self.detail,
        }


class SubagentProgress:
    """Tracks a fan-out's subagents and emits native ACTIVITY events that render as a live card.

    A multi-agent ``@app.agent`` function yields these events inline with its native stream; the
    Pydantic adapter forwards them verbatim (ADR 0009). Emit :meth:`snapshot` after adding rows
    (structural changes), then :meth:`mark` as each subagent progresses — rows update in place
    because every event shares the same ``message_id``. Example::

        progress = SubagentProgress()
        progress.add("planner", "Planning sources", status="in_progress")
        yield progress.snapshot()
        ...
        yield progress.mark("planner", "completed", summary="expert, customer, forums")

    Only the Pydantic adapter forwards these function-yielded events today; on the Claude/OpenAI
    adapters they are silently dropped (ADR 0009).
    """

    def __init__(self, message_id: str | None = None) -> None:
        self.message_id = message_id or new_id()
        self._rows: list[SubagentRow] = []
        self._index: dict[str, int] = {}

    def add(
        self,
        id: str,
        label: str,
        *,
        status: str = "pending",
        summary: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """Register a subagent row. Follow with :meth:`snapshot` to push the new structure.

        Raises ``ValueError`` on a duplicate id: rows are keyed by id, so a second ``add`` would
        orphan the first row on the card forever (and collide React keys downstream).
        """
        if id in self._index:
            raise ValueError(f"subagent row {id!r} already added")
        self._index[id] = len(self._rows)
        self._rows.append(SubagentRow(id=id, label=label, status=status, summary=summary, detail=detail))

    def set(
        self,
        id: str,
        status: str | None = None,
        *,
        summary: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """Mutate a row in place without emitting an event — use when a :meth:`snapshot` follows."""
        if id not in self._index:
            raise KeyError(f"unknown subagent row {id!r}; call add({id!r}, ...) first")
        row = self._rows[self._index[id]]
        if status is not None:
            row.status = status
        if summary is not None:
            row.summary = summary
        if detail is not None:
            row.detail = detail

    def snapshot(self) -> ActivitySnapshotEvent:
        """A full ``ACTIVITY_SNAPSHOT`` of every row — use for the first emit and after :meth:`add`."""
        return ActivitySnapshotEvent(
            message_id=self.message_id,
            activity_type=SUBAGENTS_ACTIVITY,
            content={"subagents": [row.as_dict() for row in self._rows]},
        )

    def mark(
        self,
        id: str,
        status: str | None = None,
        *,
        summary: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> ActivityDeltaEvent:
        """Update one row and return the ``ACTIVITY_DELTA`` (JSON-patch) that flips it in place.

        Rows are only ever appended, so a row's index is stable — the patch targets it directly.
        """
        self.set(id, status, summary=summary, detail=detail)
        i = self._index[id]
        patch: list[dict[str, Any]] = []
        if status is not None:
            patch.append({"op": "replace", "path": f"/subagents/{i}/status", "value": status})
        if summary is not None:
            patch.append({"op": "replace", "path": f"/subagents/{i}/summary", "value": summary})
        if detail is not None:
            patch.append({"op": "replace", "path": f"/subagents/{i}/detail", "value": detail})
        return ActivityDeltaEvent(message_id=self.message_id, activity_type=SUBAGENTS_ACTIVITY, patch=patch)


def resume_approved(entry: ResumeEntry) -> bool:
    """Whether a resume entry approves its interrupt — the one reading the adapters run on and the
    replayed card shows. Only a ``resolved`` entry whose payload says ``approved`` is one; a
    ``cancelled`` entry or any other payload (the wire type is open) is a decline."""
    return entry.status == "resolved" and isinstance(entry.payload, dict) and bool(entry.payload.get("approved"))


def resume_decisions_event(run_input: RunAgentInput) -> CustomEvent | None:
    """Log-only record of which interrupts a resume run answered, and how; None when it answers none.

    The decision reaches the server only as the run's ``resume`` entries, which are not stored, so
    without this a replayed conversation shows every answered interrupt as still pending. ``approved``
    is :func:`resume_approved`, the reading the adapters execute on.

    A ``resolved`` entry whose payload is an *answer* rather than an approval — a choice from the
    interrupt's ``response_schema`` (the Slack channel's pick-list), anything without an ``approved``
    key — is also ``answered``: its ``approved`` is ``False`` only because it approves nothing, and
    without the marker the record would read as a decline. The answer itself is not recorded. An
    approval's or a cancellation's record is unchanged.
    """
    decisions = [_decision(entry) for entry in run_input.resume or []]
    return CustomEvent(name=RESUME_DECISIONS_EVENT, value={"decisions": decisions}) if decisions else None


def _decision(entry: ResumeEntry) -> dict[str, Any]:
    decision: dict[str, Any] = {"interrupt_id": entry.interrupt_id, "approved": resume_approved(entry)}
    approval = isinstance(entry.payload, dict) and "approved" in entry.payload
    if entry.status == "resolved" and entry.payload is not None and not approval:
        decision["answered"] = True
    # An approval that changed the call's arguments says so; the arguments are not kept (ADR 0217).
    if decision["approved"] and isinstance(entry.payload, dict) and isinstance(entry.payload.get("editedArgs"), dict):
        decision["edited"] = True
    return decision


def is_resume(run_input: RunAgentInput) -> bool:
    """Whether this run answers the previous run's interrupt rather than carrying new input.

    A resume run's payload is the frontend's replayed conversation plus ``resume`` entries
    addressing the interrupts of the last ``RUN_FINISHED`` — the user typed nothing new
    (``ChatStore.respondToConfirmation`` in ``channels/web/packages/agui/src/store.ts``). Position
    alone cannot decide this: an interrupt raised *before* the agent streamed any assistant text
    (a tool-first confirmation) leaves the turn's already-answered user message trailing, and the
    trailing-only rule would then read it as new input and duplicate it (ADR 0005).
    """
    return bool(run_input.resume)


def last_user_message(run_input: RunAgentInput) -> tuple[str, str] | None:
    """(message_id, text) of the turn's NEW user message; None when the run carries none.

    Only a user message in the *trailing* position counts, and only on a run that is not a
    resume — both halves of ADR 0005. ``run_input.messages`` is the frontend replaying the whole
    conversation, so a user message followed by assistant/tool content is an old, already-answered
    one — demonstrated for a reconnect-style re-post. Treating it as new would duplicate it — into
    the event log (the user shows twice on replay) and, worse, into agent memory, where snapshot
    SDKs persist the duplicate into every later turn.
    """
    if is_resume(run_input):
        return None
    messages = run_input.messages or []
    message = messages[-1] if messages else None
    if getattr(message, "role", None) != "user":
        return None
    content = message.content
    if isinstance(content, str):
        return (message.id or new_id(), content)
    # AG-UI >= 0.1.15 multimodal user content: keep the text parts for title/log purposes.
    if isinstance(content, list):
        texts = [getattr(part, "text", None) for part in content]
        return (message.id or new_id(), " ".join(t for t in texts if t))
    return None


def newest_user_messages(run_input: RunAgentInput) -> list:
    """The trailing user message as a one-element list — the turn's actual new input.

    When server-side memory is the source of truth, everything else in ``run_input.messages`` is
    history the frontend replays back at us — already contained in the stored memory — and must be
    dropped to avoid feeding the agent duplicated history. A run whose trailing entry is not a
    user message carries no new input at all (ADR 0005; demonstrated for a reconnect-style
    re-post), and neither does a resume run, whatever sits trailing (ADR 0005): return nothing
    rather than resurface an old, already-answered message. (A trailing user message left by a
    failed earlier turn was never answered, so returning just it stays the correct retry
    semantics.)

    Takes the whole run input, not just the messages: the resume half of the rule is not readable
    from the message list alone, and ADR 0005 makes this and :func:`last_user_message` the one
    seam every adapter reduces through — they must not be able to disagree.
    """
    if is_resume(run_input):
        return []
    messages = run_input.messages or []
    message = messages[-1] if messages else None
    return [message] if getattr(message, "role", None) == "user" else []


# --- annotation-host helpers: this repo's TurnText assembly (see serve/annotations.py) -------------
# The annotation contract never reads an event log — the HOST hands classifiers their text. These
# three build it from the shapes this serving layer owns: the stored wire-event log and the AG-UI
# run input. They live here, next to the wire format they parse, so a change to the user-message
# event shape updates its producers and these consumers together.


def assistant_text_from_events(wire_events: list[dict]) -> str:
    """The turn's assistant-visible text, concatenated from the buffered wire events."""
    return "".join(e.get("delta") or "" for e in wire_events if e.get("type") == "TEXT_MESSAGE_CONTENT")


def tool_names_from_events(wire_events: list[dict]) -> tuple[str, ...]:
    """The tools the turn called, by name and in call order, from the buffered wire events."""
    return tuple(e["toolCallName"] for e in wire_events if e.get("type") == "TOOL_CALL_START" and e.get("toolCallName"))


def read_turn(turn_index: int, events: Iterable[dict]) -> dict:
    """One log turn as a conversation read answers it: ``{turn_index, user, events}``, the turn's
    log-only ``ragbits.user_message`` value set apart as ``user`` and every other wire event kept in
    stream order. The one fold of the replay read, so a copy of turns (a report excerpt, ADR 0185)
    reads back exactly as core would serve it."""
    user: Any = None
    others: list[dict] = []
    for event in events:
        if event.get("type") == "CUSTOM" and event.get("name") == USER_MESSAGE_EVENT:
            user = event.get("value")
        else:
            others.append(event)
    return {"turn_index": turn_index, "user": user, "events": others}


def user_messages_from_log(events: list[dict]) -> str:
    """The whole conversation's user-message transcript, oldest→newest, from the stored event log.

    ``events`` are ``AguiStore.load_events`` rows (each with an ``event`` wire dict). User messages
    are the log-only ``ragbits.user_message`` CUSTOM events; their ``value.content`` is joined with
    newlines. Assistant replies are excluded — the user side is what topic/language/sensitive turn
    on, and keeping it user-only lets a pre-response classification and the write-time one match.
    """
    lines: list[str] = []
    for row in events:
        event = row.get("event") or {}
        if event.get("name") == USER_MESSAGE_EVENT:
            content = (event.get("value") or {}).get("content")
            if content:
                lines.append(content)
    return "\n".join(lines)


def user_messages_from_run_input(run_input: Any) -> str:
    """The whole conversation's user-message transcript from the AG-UI run input, pre-persist.

    The ``before``-phase twin of :func:`user_messages_from_log`: the frontend replays the whole
    conversation in ``run_input.messages``, so this joins the user-role, string-content messages
    (oldest→newest, current turn included) with newlines — the same shape the log path produces, but
    available before the turn is committed, which is what a ``before`` annotator classifies over.
    """
    lines: list[str] = []
    for message in getattr(run_input, "messages", None) or []:
        if getattr(message, "role", None) == "user" and isinstance(getattr(message, "content", None), str):
            lines.append(message.content)
    return "\n".join(lines)
