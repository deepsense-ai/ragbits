"""Claude Agent SDK message stream → AG-UI events.

The Claude Agent SDK has no AG-UI support, so this mapper is the Claude half of "one protocol for
every SDK". It consumes the objects ``query()`` yields and emits the AG-UI vocabulary the web
channel's fold consumes (``channels/web/packages/agui/src/reducer.ts`` is the spec, ADR 0003):

- token-level streaming comes from ``StreamEvent`` (requires ``include_partial_messages=True``):
  raw Anthropic stream events — ``content_block_start/delta/stop`` — become
  ``TEXT_MESSAGE_*`` / ``REASONING_*`` / ``TOOL_CALL_*`` sequences;
- once any stream event has been seen, complete top-level ``AssistantMessage``s are treated as
  duplicates of what was already streamed and emit nothing. Without partial messages (older CLI,
  tests), complete messages emit whole blocks — same events, one delta per block;
- subagent traffic (``parent_tool_use_id`` set) is never token-streamed: its complete messages emit
  whole, so nested tool activity still shows up;
- tool results ride on ``UserMessage`` (the SDK echoes them, never our prompt) and always emit
  ``TOOL_CALL_RESULT``.

The mapper is pure state-machine over SDK dataclasses — no I/O — so it is unit-testable without the
``claude`` CLI.
"""

from __future__ import annotations

import json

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
from claude_agent_sdk import AssistantMessage, UserMessage
from claude_agent_sdk.types import (
    StreamEvent,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
)
from rb2.core.events import flatten_tool_result, new_id

from .connected_tools import wire_name


class ClaudeAguiMapper:
    """Stateful mapper for ONE run. Feed every message ``query()`` yields to ``map()`` in order."""

    def __init__(self) -> None:
        self._streaming = False  # saw StreamEvents => complete top-level AssistantMessages are dupes
        self._message_id: str = new_id()  # current API message id (from message_start)
        self._open_blocks: dict[int, tuple[str, str]] = {}  # stream index -> (kind, event id)
        self.last_model: str | None = None
        self.tool_calls = 0

    def map(self, message: object) -> list[BaseEvent]:
        if isinstance(message, StreamEvent):
            if message.parent_tool_use_id:  # subagent partials: skip, its complete messages emit
                return []
            return self._map_stream_event(message.event)
        if isinstance(message, AssistantMessage):
            return self._map_assistant(message)
        if isinstance(message, UserMessage):
            return self._map_user(message)
        return []  # SystemMessage / ResultMessage carry no displayable content

    # --- token-level path (raw Anthropic stream events, as dicts) --------------------------------

    def _map_stream_event(self, event: dict) -> list[BaseEvent]:
        self._streaming = True
        etype = event.get("type")

        if etype == "message_start":
            self._message_id = (event.get("message") or {}).get("id") or new_id()
            model = (event.get("message") or {}).get("model")
            if model:
                self.last_model = model
            return []

        if etype == "content_block_start":
            index = event.get("index", 0)
            block = event.get("content_block") or {}
            btype = block.get("type")
            if btype == "text":
                block_id = f"{self._message_id}:{index}"
                self._open_blocks[index] = ("text", block_id)
                return [TextMessageStartEvent(message_id=block_id, role="assistant")]
            if btype in ("thinking", "redacted_thinking"):
                block_id = f"{self._message_id}:{index}"
                self._open_blocks[index] = ("reasoning", block_id)
                return [
                    ReasoningStartEvent(message_id=block_id),
                    ReasoningMessageStartEvent(message_id=block_id, role="reasoning"),
                ]
            if btype == "tool_use":
                tool_id = block.get("id") or new_id()
                self._open_blocks[index] = ("tool", tool_id)
                self.tool_calls += 1
                # The MCP prefix is Claude's transport, not the tool's name — see wire_name.
                return [ToolCallStartEvent(tool_call_id=tool_id, tool_call_name=wire_name(block.get("name", "")))]
            self._open_blocks[index] = ("other", "")
            return []

        if etype == "content_block_delta":
            open_block = self._open_blocks.get(event.get("index", 0))
            if not open_block:
                return []
            kind, block_id = open_block
            delta = event.get("delta") or {}
            if kind == "text" and delta.get("type") == "text_delta":
                return [TextMessageContentEvent(message_id=block_id, delta=delta.get("text", ""))]
            if kind == "reasoning" and delta.get("type") == "thinking_delta":
                return [ReasoningMessageContentEvent(message_id=block_id, delta=delta.get("thinking", ""))]
            if kind == "tool" and delta.get("type") == "input_json_delta":
                return [ToolCallArgsEvent(tool_call_id=block_id, delta=delta.get("partial_json", ""))]
            return []

        if etype == "content_block_stop":
            open_block = self._open_blocks.pop(event.get("index", 0), None)
            if not open_block:
                return []
            kind, block_id = open_block
            if kind == "text":
                return [TextMessageEndEvent(message_id=block_id)]
            if kind == "reasoning":
                return [ReasoningMessageEndEvent(message_id=block_id), ReasoningEndEvent(message_id=block_id)]
            if kind == "tool":
                return [ToolCallEndEvent(tool_call_id=block_id)]
            return []

        return []  # message_delta / message_stop / ping

    # --- whole-message path (fallback without partials; always used for subagent messages) -------

    def _map_assistant(self, message: AssistantMessage) -> list[BaseEvent]:
        if message.model:
            self.last_model = message.model
        if self._streaming and not message.parent_tool_use_id:
            return []  # already emitted token-by-token above
        events: list[BaseEvent] = []
        base_id = message.message_id or message.uuid or new_id()
        for index, block in enumerate(message.content):
            block_id = f"{base_id}:{index}"
            if isinstance(block, TextBlock):
                events += [
                    TextMessageStartEvent(message_id=block_id, role="assistant"),
                    TextMessageContentEvent(message_id=block_id, delta=block.text),
                    TextMessageEndEvent(message_id=block_id),
                ]
            elif isinstance(block, ThinkingBlock):
                events += [
                    ReasoningStartEvent(message_id=block_id),
                    ReasoningMessageStartEvent(message_id=block_id, role="reasoning"),
                    ReasoningMessageContentEvent(message_id=block_id, delta=block.thinking),
                    ReasoningMessageEndEvent(message_id=block_id),
                    ReasoningEndEvent(message_id=block_id),
                ]
            elif isinstance(block, ToolUseBlock):
                self.tool_calls += 1
                events += [
                    ToolCallStartEvent(tool_call_id=block.id, tool_call_name=wire_name(block.name)),
                    ToolCallArgsEvent(tool_call_id=block.id, delta=json.dumps(block.input)),
                    ToolCallEndEvent(tool_call_id=block.id),
                ]
        return events

    def _map_user(self, message: UserMessage) -> list[BaseEvent]:
        """The SDK's UserMessages carry tool results (it never echoes our prompt)."""
        if isinstance(message.content, str):
            return []
        events: list[BaseEvent] = []
        for block in message.content:
            if isinstance(block, ToolResultBlock):
                events.append(
                    ToolCallResultEvent(
                        message_id=new_id(),
                        tool_call_id=block.tool_use_id,
                        content=flatten_tool_result(block.content),
                    )
                )
        return events
