"""Ragbits v1 agent stream → AG-UI events.

Ragbits v1 has no AG-UI support, so this mapper is the ragbits half of "one protocol for every SDK"
(``OpenAIAguiMapper`` and ``ClaudeAguiMapper`` are the sibling precedents). It consumes the items
``Agent.run_streaming()`` yields and emits the AG-UI vocabulary the ragbits frontend already renders.

The stream it sees is the one ``AgentResultStreaming.__anext__`` hands out, which is *not* the raw
generator (``ragbits/agents/_main.py``):

- ``Usage`` items are swallowed by the handle (stored on ``.usage``) — they never reach here;
- a ``ToolEvent`` is unwrapped to its bare ``.content``, so an arbitrary object with no ragbits type
  is a tool progress payload, not an error. That unwrapping is also why a tool that yields plain
  ``str`` progress is indistinguishable from model text and renders as assistant text — the same
  conflation v1's own consumers live with.

Everything else maps by type:

- ``Reasoning`` → ``REASONING_*``. It is a ``str`` **subclass**, so it has to be matched before
  plain text or the model's private thinking would render as its answer;
- ``str`` → a lazily opened ``TEXT_MESSAGE_*`` block (closed on the next tool call, or at :meth:`finish`);
- ``ToolCall`` / ``ToolCallResult`` → ``TOOL_CALL_START``/``ARGS``/``END`` and ``TOOL_CALL_RESULT``,
  joined on the call id;
- ``DownstreamAgentResult`` → a row on the native SUBAGENTS activity card, with the nested item
  recursed through this same mapper so a subagent's text and tools still render;
- tool progress payloads → a replaceable TOOL_EVENTS activity card (``ACTIVITY_SNAPSHOT`` +
  ``ACTIVITY_DELTA``), which is what v1's retired ``ragbits.clear_message`` became;
- ``ConfirmationRequest`` → collected on :attr:`confirmations` for the adapter to report; the
  adapter sends the requests as interrupts and translates the answers on resume.

The mapper is a pure state machine over ragbits objects — no I/O — so it is unit-testable without an
LLM.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

from ag_ui.core import (
    ActivityDeltaEvent,
    ActivitySnapshotEvent,
    BaseEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
)
from ag_ui.core.events import (
    ReasoningEndEvent,
    ReasoningMessageContentEvent,
    ReasoningMessageEndEvent,
    ReasoningMessageStartEvent,
    ReasoningStartEvent,
)
from rb2.adapter import SubagentProgress, flatten_tool_result, new_id

from ragbits.agents import DownstreamAgentResult
from ragbits.agents.confirmation import ConfirmationRequest
from ragbits.agents.tool import ToolCallResult
from ragbits.core.llms.base import Reasoning, ToolCall
from ragbits.core.prompt.base import BasePrompt

logger = logging.getLogger("serve")

#: ``activityType`` for the replaceable card a tool's progress events render into. Generic on
#: purpose: a ``ToolEvent`` payload is arbitrary, so the frontend's default activity block (a
#: labeled JSON card) is the honest rendering — nothing is dropped, nothing is over-claimed.
TOOL_EVENTS_ACTIVITY = "TOOL_EVENTS"


class RagbitsAguiMapper:
    """Stateful mapper for ONE run. Feed every item the stream yields to :meth:`map`, in order, then
    drain :meth:`finish` so a trailing text block is closed."""

    def __init__(self) -> None:
        self._text_id: str | None = None
        self._reasoning_id: str | None = None
        self._tool_events: list[Any] = []
        self._tool_events_id = new_id()
        self._subagents: SubagentProgress | None = None
        self._subagent_ids: set[str] = set()
        #: Confirmation requests raised this run, in order — the adapter reports them as interrupts.
        self.confirmations: list[ConfirmationRequest] = []
        #: The tool call each confirmation holds, by confirmation id, so its card names the call.
        self.confirmation_calls: dict[str, str] = {}
        self._calls: list[ToolCall] = []

    def map(self, item: object) -> Iterator[BaseEvent]:
        """Yield the AG-UI events for one streamed item (a generator: bookkeeping items yield none)."""
        match item:
            case Reasoning():  # a str subclass — must precede the plain-text case
                yield from self._reasoning(item)
            case str():
                yield from self._text(item)
            case ToolCall():
                yield from self._tool_call(item)
            case ToolCallResult():
                yield from self._tool_result(item)
            case ConfirmationRequest():
                self.confirmations.append(item)
                self._hold_call(item)
            case DownstreamAgentResult():
                yield from self._downstream(item)
            case BasePrompt() | SimpleNamespace():
                pass  # the handle's bookkeeping items (final history / trace outputs)
            case _:
                yield from self._tool_event(item)

    def finish(self) -> Iterator[BaseEvent]:
        """Close whatever is still open at the end of the run."""
        yield from self._close_reasoning()
        yield from self._close_text()

    # --- text & reasoning ------------------------------------------------------------------------

    def _text(self, delta: str) -> Iterator[BaseEvent]:
        if not delta:
            return
        yield from self._close_reasoning()  # thinking ends where the answer begins
        if self._text_id is None:
            self._text_id = new_id()
            yield TextMessageStartEvent(message_id=self._text_id, role="assistant")
        yield TextMessageContentEvent(message_id=self._text_id, delta=delta)

    def _close_text(self) -> Iterator[BaseEvent]:
        if self._text_id is not None:
            yield TextMessageEndEvent(message_id=self._text_id)
            self._text_id = None

    def _reasoning(self, delta: str) -> Iterator[BaseEvent]:
        if not delta:
            return
        if self._reasoning_id is None:
            self._reasoning_id = new_id()
            yield ReasoningStartEvent(message_id=self._reasoning_id)
            yield ReasoningMessageStartEvent(message_id=self._reasoning_id, role="reasoning")
        yield ReasoningMessageContentEvent(message_id=self._reasoning_id, delta=delta)

    def _close_reasoning(self) -> Iterator[BaseEvent]:
        if self._reasoning_id is not None:
            yield ReasoningMessageEndEvent(message_id=self._reasoning_id)
            yield ReasoningEndEvent(message_id=self._reasoning_id)
            self._reasoning_id = None

    # --- tools -----------------------------------------------------------------------------------

    @property
    def tool_calls(self) -> int:
        """How many tool calls the run made, for the turn's usage row."""
        return len(self._calls)

    def _hold_call(self, request: ConfirmationRequest) -> None:
        """Note the call a confirmation holds: ragbits streams every call of a turn before its hooks ask,
        and older v1 requests carry the tool and arguments without a call id.

        The one call of that tool with those arguments. A hook that rewrote the arguments, or two calls
        alike, leave the card naming no call, which shows the call as it ran rather than another as held.
        """
        held = [call for call in self._calls if call.name == request.tool_name and call.arguments == request.arguments]
        if len(held) == 1:
            self.confirmation_calls[request.confirmation_id] = held[0].id

    def _tool_call(self, call: ToolCall) -> Iterator[BaseEvent]:
        # A tool call ends the current text block: the frontend renders blocks in arrival order, and
        # leaving it open would put the tool card inside the assistant's message.
        yield from self._close_reasoning()
        yield from self._close_text()
        self._calls.append(call)
        yield ToolCallStartEvent(tool_call_id=call.id, tool_call_name=call.name)
        yield ToolCallArgsEvent(tool_call_id=call.id, delta=json.dumps(call.arguments, default=str))
        yield ToolCallEndEvent(tool_call_id=call.id)

    def _tool_result(self, result: ToolCallResult) -> Iterator[BaseEvent]:
        yield ToolCallResultEvent(
            message_id=new_id(),
            tool_call_id=result.id,
            content=flatten_tool_result(result.result),
        )

    def _tool_event(self, payload: object) -> Iterator[BaseEvent]:
        """A tool's live progress payload — appended to one card that updates in place."""
        self._tool_events.append(_jsonable(payload))
        if len(self._tool_events) == 1:
            yield ActivitySnapshotEvent(
                message_id=self._tool_events_id,
                activity_type=TOOL_EVENTS_ACTIVITY,
                content={"events": list(self._tool_events)},
            )
            return
        yield ActivityDeltaEvent(
            message_id=self._tool_events_id,
            activity_type=TOOL_EVENTS_ACTIVITY,
            patch=[{"op": "add", "path": f"/events/{len(self._tool_events) - 1}", "value": self._tool_events[-1]}],
        )

    # --- subagents -------------------------------------------------------------------------------

    def _downstream(self, result: DownstreamAgentResult) -> Iterator[BaseEvent]:
        """One item streamed from a tool that is itself an agent.

        The row tracks the subagent's progress; the nested item still goes through :meth:`map` so a
        subagent's own text and tool calls reach the timeline instead of being summarized away.
        """
        agent_id = result.agent_id or "subagent"
        if agent_id not in self._subagent_ids:
            self._subagent_ids.add(agent_id)
            progress = self._subagent_progress()
            progress.add(agent_id, agent_id, status="in_progress")
            yield progress.snapshot()
        yield from self.map(result.item)
        if isinstance(result.item, BasePrompt):
            # The subagent yields its final prompt-with-history last: its run is over.
            yield self._subagent_progress().mark(agent_id, "completed")

    def _subagent_progress(self) -> SubagentProgress:
        if self._subagents is None:
            self._subagents = SubagentProgress()
        return self._subagents


def _jsonable(payload: object) -> Any:
    """A JSON-safe view of an arbitrary tool-event payload (pydantic model, dataclass, or plain).

    The payload is display-only, so a value ``json.dumps`` cannot serialize — a circular reference
    (``ValueError``), a structure deep enough to blow the stack (``RecursionError``) — is repaired
    to its ``repr`` with a log line rather than allowed to kill the whole turn, matching how every
    other malformed-input path in this package behaves.
    """
    if isinstance(payload, str | int | float | bool) or payload is None:
        return payload
    try:
        dump = getattr(payload, "model_dump", None)
        if callable(dump):
            return json.loads(json.dumps(dump(), default=str))
        return json.loads(json.dumps(payload, default=str))
    except (ValueError, RecursionError, TypeError) as exc:  # ValueError covers circular refs
        logger.warning("tool payload of type %s is not JSON-serializable (%s) — using its repr", type(payload), exc)
        try:
            return repr(payload)
        except Exception:
            return f"<unserializable {type(payload).__name__}>"
