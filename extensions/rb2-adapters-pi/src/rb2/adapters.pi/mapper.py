"""Pi RPC event stream → AG-UI events.

Pi has no AG-UI support, so this mapper is the Pi half of "one protocol for every SDK". It consumes
the agent events ``pi --mode rpc`` writes to stdout (Pi's ``docs/rpc.md``) and emits the AG-UI
vocabulary the web channel's fold consumes (``channels/web/packages/agui/src/reducer.ts``, ADR 0003):

- token level comes from ``message_update``: its ``assistantMessageEvent`` is a delta keyed by
  ``contentIndex`` — ``text_*`` → ``TEXT_MESSAGE_*``, ``thinking_*`` → ``REASONING_*``,
  ``toolcall_*`` → ``TOOL_CALL_START/ARGS/END``;
- a text or reasoning block opens on its first non-empty delta, not on ``*_start``: reasoning models
  routinely open a thinking block and never stream a word into it (the reasoning is encrypted), and
  an empty reasoning card in the timeline says nothing;
- ``message_end`` is authoritative (Pi says so): blocks still open are closed there — an aborted or
  failed message never sends its ``*_end`` — and any content block that was never streamed is
  emitted whole, so a provider that does not stream a block type still shows it;
- tool results come from ``tool_execution_end`` and always emit ``TOOL_CALL_RESULT``; the
  ``toolResult`` message that follows repeats them and emits nothing.

Besides events, the mapper keeps what the adapter needs to finish the turn: every completed assistant
message (the usage of each model call), the last stop reason and error, the model, and whether an
overflow compaction failed. It is a pure state machine over dicts — no I/O — so it is unit-testable
without the ``pi`` CLI.
"""

from __future__ import annotations

import json
from typing import Any

from ag_ui.core import (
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
from rb2.core.events import flatten_tool_result, new_id


class _Block:
    """One content block of the assistant message being streamed."""

    __slots__ = ("kind", "event_id", "opened", "args_streamed")

    def __init__(self, kind: str, event_id: str) -> None:
        self.kind = kind  # "text" | "reasoning" | "tool"
        self.event_id = event_id
        self.opened = False
        self.args_streamed = False


class PiAguiMapper:
    """Stateful mapper for ONE turn. Feed every agent event ``pi --mode rpc`` prints to ``map()``."""

    def __init__(self) -> None:
        self._message_id = new_id()
        self._blocks: dict[int, _Block] = {}
        self._emitted: set[int] = set()  # content indexes of the current message already on the wire
        #: Every completed assistant message of the turn, in order — one per model call.
        self.assistant_messages: list[dict[str, Any]] = []
        #: The ``usage`` of each compaction summary Pi generated this turn (it is a model call too).
        self.compaction_usage: list[dict[str, Any]] = []
        self.tool_calls = 0
        self.last_model: str | None = None
        self.last_provider: str | None = None
        self.stop_reason: str | None = None
        self.error_message: str | None = None
        #: An overflow-triggered compaction failed: the conversation no longer fits the model.
        self.overflow_failed = False
        #: ``agent_settled`` arrived — Pi will not continue on its own (no retry, no queued prompt).
        self.settled = False

    def map(self, event: dict[str, Any]) -> list[BaseEvent]:
        etype = event.get("type")
        if etype == "message_start":
            return self._message_start(event.get("message") or {})
        if etype == "message_update":
            return self._message_update(event.get("assistantMessageEvent") or {})
        if etype == "message_end":
            return self._message_end(event.get("message") or {})
        if etype == "tool_execution_end":
            return self._tool_result(event)
        if etype == "compaction_end":
            self._compaction_end(event)
        elif etype == "agent_settled":
            self.settled = True
        return []  # agent_start/end, turn_*, tool_execution_start/update, queue_update, retries

    # --- assistant messages -----------------------------------------------------------------------

    def _message_start(self, message: dict[str, Any]) -> list[BaseEvent]:
        if message.get("role") != "assistant":
            return []
        self._message_id = new_id()
        self._blocks = {}
        self._emitted = set()
        self._note_model(message)
        return []

    def _message_update(self, delta: dict[str, Any]) -> list[BaseEvent]:
        dtype = str(delta.get("type") or "")
        index = int(delta.get("contentIndex") or 0)
        kind, _, phase = dtype.rpartition("_")
        if kind == "toolcall":
            return self._tool_call_delta(index, phase, delta)
        if kind not in ("text", "thinking"):
            return []
        block = self._blocks.get(index)
        if block is None:
            block = self._blocks[index] = _Block(
                "text" if kind == "text" else "reasoning", f"{self._message_id}:{index}"
            )
        if phase == "delta":
            text = delta.get("delta") or ""
            if not text:
                return []
            events = self._open(block)
            self._emitted.add(index)
            return [*events, self._content(block, text)]
        if phase == "end":
            events: list[BaseEvent] = []
            if not block.opened:
                # A block the provider sent whole, without deltas: emit it now, or not at all if empty.
                text = delta.get("content") or ""
                if not text:
                    return []
                events = [*self._open(block), self._content(block, text)]
            self._emitted.add(index)
            self._blocks.pop(index, None)
            return [*events, *self._close(block)]
        return []  # *_start: opened lazily on the first non-empty delta

    def _tool_call_delta(self, index: int, phase: str, delta: dict[str, Any]) -> list[BaseEvent]:
        if phase == "start":
            block = self._blocks[index] = _Block("tool", str(delta.get("id") or new_id()))
            block.opened = True
            self.tool_calls += 1
            self._emitted.add(index)
            return [ToolCallStartEvent(tool_call_id=block.event_id, tool_call_name=str(delta.get("toolName") or ""))]
        block = self._blocks.get(index)
        if phase == "delta":
            if block is None or not delta.get("delta"):
                return []
            block.args_streamed = True
            return [ToolCallArgsEvent(tool_call_id=block.event_id, delta=delta["delta"])]
        if phase == "end":
            call = delta.get("toolCall") or {}
            self._blocks.pop(index, None)
            self._emitted.add(index)
            if block is None:  # never saw toolcall_start: emit the finished call whole
                return self._whole_tool_call(call)
            events: list[BaseEvent] = []
            if not block.args_streamed and call.get("arguments") is not None:
                events.append(ToolCallArgsEvent(tool_call_id=block.event_id, delta=json.dumps(call["arguments"])))
            return [*events, ToolCallEndEvent(tool_call_id=block.event_id)]
        return []

    def _message_end(self, message: dict[str, Any]) -> list[BaseEvent]:
        if message.get("role") != "assistant":
            return []
        self._note_model(message)
        events: list[BaseEvent] = []
        # An aborted or failed message stops mid-block and never sends the *_end deltas.
        for index in sorted(self._blocks):
            events += self._close(self._blocks[index])
            self._emitted.add(index)
        self._blocks = {}
        for index, part in enumerate(message.get("content") or []):
            if index not in self._emitted and isinstance(part, dict):
                events += self._whole_part(index, part)
        self._emitted = set()
        self.assistant_messages.append(message)
        self.stop_reason = message.get("stopReason")
        self.error_message = message.get("errorMessage") if self.stop_reason == "error" else None
        return events

    def _whole_part(self, index: int, part: dict[str, Any]) -> list[BaseEvent]:
        ptype = part.get("type")
        if ptype == "toolCall":
            return self._whole_tool_call(part)
        text = part.get("text") if ptype == "text" else part.get("thinking") if ptype == "thinking" else None
        if not text:
            return []
        block = _Block("text" if ptype == "text" else "reasoning", f"{self._message_id}:{index}")
        return [*self._open(block), self._content(block, text), *self._close(block)]

    def _whole_tool_call(self, call: dict[str, Any]) -> list[BaseEvent]:
        tool_id = str(call.get("id") or new_id())
        self.tool_calls += 1
        return [
            ToolCallStartEvent(tool_call_id=tool_id, tool_call_name=str(call.get("name") or "")),
            ToolCallArgsEvent(tool_call_id=tool_id, delta=json.dumps(call.get("arguments") or {})),
            ToolCallEndEvent(tool_call_id=tool_id),
        ]

    # --- tool results, compaction -----------------------------------------------------------------

    def _tool_result(self, event: dict[str, Any]) -> list[BaseEvent]:
        result = event.get("result") or {}
        content = result.get("content") if isinstance(result, dict) else result
        return [
            ToolCallResultEvent(
                message_id=new_id(),
                tool_call_id=str(event.get("toolCallId") or ""),
                content=flatten_tool_result(content),
            )
        ]

    def _compaction_end(self, event: dict[str, Any]) -> None:
        result = event.get("result")
        if isinstance(result, dict) and isinstance(result.get("usage"), dict):
            self.compaction_usage.append(result["usage"])
        if event.get("reason") == "overflow" and result is None and not event.get("aborted"):
            self.overflow_failed = True

    # --- block plumbing ---------------------------------------------------------------------------

    def _note_model(self, message: dict[str, Any]) -> None:
        if message.get("model"):
            self.last_model = message["model"]
        if message.get("provider"):
            self.last_provider = message["provider"]

    @staticmethod
    def _open(block: _Block) -> list[BaseEvent]:
        if block.opened:
            return []
        block.opened = True
        if block.kind == "text":
            return [TextMessageStartEvent(message_id=block.event_id, role="assistant")]
        return [
            ReasoningStartEvent(message_id=block.event_id),
            ReasoningMessageStartEvent(message_id=block.event_id, role="reasoning"),
        ]

    @staticmethod
    def _content(block: _Block, text: str) -> BaseEvent:
        if block.kind == "text":
            return TextMessageContentEvent(message_id=block.event_id, delta=text)
        return ReasoningMessageContentEvent(message_id=block.event_id, delta=text)

    @staticmethod
    def _close(block: _Block) -> list[BaseEvent]:
        if not block.opened:
            return []
        if block.kind == "text":
            return [TextMessageEndEvent(message_id=block.event_id)]
        if block.kind == "reasoning":
            return [ReasoningMessageEndEvent(message_id=block.event_id), ReasoningEndEvent(message_id=block.event_id)]
        return [ToolCallEndEvent(tool_call_id=block.event_id)]
