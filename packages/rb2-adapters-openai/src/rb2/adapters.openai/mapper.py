"""OpenAI Agents SDK event stream → AG-UI events.

The OpenAI Agents SDK has no AG-UI support, so this mapper is the OpenAI half of "one protocol for
every SDK" (the Claude adapter's ``ClaudeAguiMapper`` is the sibling precedent). It consumes the
objects ``Runner.run_streamed(...).stream_events()`` yields and emits the AG-UI vocabulary the
ragbits frontend consumes:

- token-level streaming comes from ``RawResponsesStreamEvent`` — raw OpenAI Responses API events
  (``response.output_item.added`` / ``*.delta`` / ``response.output_item.done``) become
  ``TEXT_MESSAGE_*`` / ``REASONING_*`` / ``TOOL_CALL_*`` sequences;
- the SDK also re-announces the same content as higher-level ``RunItemStreamEvent``s
  (``message_output_created`` / ``reasoning_item_created`` / ``tool_called``); against the Responses
  API streaming path these are always duplicates of what the raw events already streamed, so the
  mapper emits nothing for them;
- tool *results* never arrive as token deltas, so ``tool_output`` ``RunItemStreamEvent``s always
  emit ``TOOL_CALL_RESULT`` (this is the two-granularities bend: text/args stream, results don't).

Blocks are keyed by the Responses API ``item_id`` (the string every delta carries), mapping to the
AG-UI id we emit under — which for tool blocks is the ``call_id`` (what ``TOOL_CALL_RESULT`` joins
on), not the item id.

The mapper is a pure state-machine over SDK objects — no I/O — so it is unit-testable without the
OpenAI API.
"""

from __future__ import annotations

from collections.abc import Iterator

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
from agents.stream_events import (
    RawResponsesStreamEvent,
    RunItemStreamEvent,
)
from rb2.serve.events import flatten_tool_result, new_id


class OpenAIAguiMapper:
    """Stateful mapper for ONE run. Feed every event ``stream_events()`` yields to ``map()`` in order."""

    def __init__(self) -> None:
        self._open_blocks: dict[str, tuple[str, str]] = {}  # item_id -> (kind, agui id)
        # response_id -> model, sniffed off response.created/completed. A handoff run bills several
        # models across several responses; keeping the map (not just the last) lets the adapter
        # attribute each raw_responses row to the model that actually served it.
        self.models_by_response: dict[str, str] = {}
        self.last_model: str | None = None
        self.tool_calls = 0

    def map(self, event: object) -> Iterator[BaseEvent]:
        """Yield the AG-UI events for one SDK stream event (a generator: no-op events yield nothing).

        Empty on the vast majority of raw token events, so a generator avoids allocating a throwaway
        list per event on the streaming hot path — the adapter drives it with ``yield from``.
        """
        if isinstance(event, RawResponsesStreamEvent):
            yield from self._map_raw(event.data)
        elif isinstance(event, RunItemStreamEvent):
            yield from self._map_run_item(event)
        # AgentUpdatedStreamEvent (handoff bookkeeping) and anything else: no displayable content.

    # --- token-level path (raw OpenAI Responses API events) --------------------------------------

    def _map_raw(self, data: object) -> Iterator[BaseEvent]:
        etype = getattr(data, "type", None)

        if etype in ("response.created", "response.completed", "response.in_progress"):
            response = getattr(data, "response", None)
            model = getattr(response, "model", None)
            if model:
                self.last_model = model
                response_id = getattr(response, "id", None)
                if response_id:
                    self.models_by_response[response_id] = model
        elif etype == "response.output_item.added":
            yield from self._open(getattr(data, "item", None))
        elif etype == "response.output_text.delta":
            yield from self._content(getattr(data, "item_id", None), "text", getattr(data, "delta", ""))
        elif etype in ("response.reasoning_text.delta", "response.reasoning_summary_text.delta"):
            yield from self._content(getattr(data, "item_id", None), "reasoning", getattr(data, "delta", ""))
        elif etype == "response.function_call_arguments.delta":
            yield from self._content(getattr(data, "item_id", None), "tool", getattr(data, "delta", ""))
        elif etype == "response.output_item.done":
            yield from self._close(getattr(getattr(data, "item", None), "id", None))
        # else: content_part.*, *.done text mirrors, refusal, audio, etc. — nothing to emit.

    def _open(self, item: object) -> Iterator[BaseEvent]:
        item_id = getattr(item, "id", None)
        itype = getattr(item, "type", None)
        if item_id is None:
            return
        if itype == "message":
            self._open_blocks[item_id] = ("text", item_id)
            yield TextMessageStartEvent(message_id=item_id, role="assistant")
        elif itype == "reasoning":
            self._open_blocks[item_id] = ("reasoning", item_id)
            yield ReasoningStartEvent(message_id=item_id)
            yield ReasoningMessageStartEvent(message_id=item_id, role="reasoning")
        elif itype == "function_call":
            call_id = getattr(item, "call_id", None) or item_id
            self._open_blocks[item_id] = ("tool", call_id)
            self.tool_calls += 1
            yield ToolCallStartEvent(tool_call_id=call_id, tool_call_name=getattr(item, "name", "") or "")

    def _content(self, item_id: object, expected_kind: str, delta: str) -> Iterator[BaseEvent]:
        open_block = self._open_blocks.get(item_id) if item_id is not None else None
        if not open_block:
            return
        kind, agui_id = open_block
        if kind != expected_kind:
            return
        if kind == "text":
            yield TextMessageContentEvent(message_id=agui_id, delta=delta or "")
        elif kind == "reasoning":
            yield ReasoningMessageContentEvent(message_id=agui_id, delta=delta or "")
        elif kind == "tool":
            yield ToolCallArgsEvent(tool_call_id=agui_id, delta=delta or "")

    def _close(self, item_id: object) -> Iterator[BaseEvent]:
        open_block = self._open_blocks.pop(item_id, None) if item_id is not None else None
        if not open_block:
            return
        kind, agui_id = open_block
        if kind == "text":
            yield TextMessageEndEvent(message_id=agui_id)
        elif kind == "reasoning":
            yield ReasoningMessageEndEvent(message_id=agui_id)
            yield ReasoningEndEvent(message_id=agui_id)
        elif kind == "tool":
            yield ToolCallEndEvent(tool_call_id=agui_id)

    # --- item-level path (whole RunItems) --------------------------------------------------------

    def _map_run_item(self, event: RunItemStreamEvent) -> Iterator[BaseEvent]:
        # Tool results never stream as raw deltas, so this is the only content the item-level path
        # emits — every other RunItemStreamEvent (message_output_created / reasoning_item_created /
        # tool_called) merely re-announces content the raw events already streamed.
        if event.name == "tool_output":
            item = event.item
            # ToolCallOutputItem.call_id is a property that reads call_id/id off the raw item for
            # both dict and Pydantic shapes (so LocalShellCallOutput, which keys id not call_id,
            # still joins its TOOL_CALL_START); output is a plain field. Using them avoids a full
            # model_dump() of the payload and the empty-id degradation of the old dict path.
            call_id = getattr(item, "call_id", None) or ""
            content = flatten_tool_result(getattr(item, "output", None))
            yield ToolCallResultEvent(message_id=new_id(), tool_call_id=call_id, content=content)
