"""``RagbitsAguiMapper`` unit tests — the ragbits v1 → AG-UI translation, in isolation.

The mapper is a pure state machine over v1 objects, so these drive it with hand-built items: no
LLM, no network, no database. What is asserted is the shape the frontend actually consumes —
block open/close ordering, the ids tool results join on, and the two things easy to get silently
wrong: ``Reasoning`` is a ``str`` subclass (private thinking must not render as the answer) and an
unrecognised object is a tool's progress payload, not an error.
"""

from __future__ import annotations

import json

from ag_ui.core import EventType
from ragbits.agents import DownstreamAgentResult
from ragbits.agents.confirmation import ConfirmationRequest
from ragbits.agents.tool import ToolCallResult
from ragbits.core.llms.base import Reasoning, ToolCall
from ragbits.core.prompt.base import SimplePrompt
from rb2.adapters.ragbits import RagbitsAguiMapper
from rb2.adapters.ragbits.mapper import TOOL_EVENTS_ACTIVITY


def _map(items: list[object]) -> list:
    mapper = RagbitsAguiMapper()
    events = [event for item in items for event in mapper.map(item)]
    return events + list(mapper.finish())


def _types(events: list) -> list[EventType]:
    return [event.type for event in events]


def test_text_chunks_become_one_message_block():
    events = _map(["Hel", "lo"])

    assert _types(events) == [
        EventType.TEXT_MESSAGE_START,
        EventType.TEXT_MESSAGE_CONTENT,
        EventType.TEXT_MESSAGE_CONTENT,
        EventType.TEXT_MESSAGE_END,
    ]
    # one block: every event shares the message id opened by the first chunk
    assert len({event.message_id for event in events}) == 1
    assert "".join(e.delta for e in events if e.type == EventType.TEXT_MESSAGE_CONTENT) == "Hello"


def test_empty_chunks_do_not_open_a_block():
    assert _map([""]) == []


def test_reasoning_is_not_rendered_as_assistant_text():
    """``Reasoning`` subclasses ``str``; matched after it, the model's thinking would BE the answer."""
    events = _map([Reasoning("thinking..."), "the answer"])

    assert _types(events) == [
        EventType.REASONING_START,
        EventType.REASONING_MESSAGE_START,
        EventType.REASONING_MESSAGE_CONTENT,
        # the answer closes the thinking block before opening its own
        EventType.REASONING_MESSAGE_END,
        EventType.REASONING_END,
        EventType.TEXT_MESSAGE_START,
        EventType.TEXT_MESSAGE_CONTENT,
        EventType.TEXT_MESSAGE_END,
    ]
    content = next(e for e in events if e.type == EventType.TEXT_MESSAGE_CONTENT)
    assert content.delta == "the answer"


def test_tool_call_closes_the_open_text_block_first():
    """Blocks render in arrival order: an open text block would swallow the tool card."""
    call = ToolCall(id="call-1", type="function", name="get_weather", arguments='{"city": "Lisbon"}')
    events = _map(["Let me check. ", call, ToolCallResult(id="call-1", name="get_weather", arguments={}, result="18C")])

    assert _types(events) == [
        EventType.TEXT_MESSAGE_START,
        EventType.TEXT_MESSAGE_CONTENT,
        EventType.TEXT_MESSAGE_END,
        EventType.TOOL_CALL_START,
        EventType.TOOL_CALL_ARGS,
        EventType.TOOL_CALL_END,
        EventType.TOOL_CALL_RESULT,
    ]
    args = next(e for e in events if e.type == EventType.TOOL_CALL_ARGS)
    assert json.loads(args.delta) == {"city": "Lisbon"}
    # the result joins the call on the SAME id, which is what pairs them in the UI
    assert next(e for e in events if e.type == EventType.TOOL_CALL_RESULT).tool_call_id == "call-1"


def test_tool_call_count_is_tracked_for_the_turn_usage_row():
    mapper = RagbitsAguiMapper()
    for i in range(2):
        list(mapper.map(ToolCall(id=f"c{i}", type="function", name="t", arguments="{}")))
    assert mapper.tool_calls == 2


def test_tool_event_payloads_build_one_card_that_updates_in_place():
    """``AgentResultStreaming`` unwraps a ToolEvent to its bare content, so an unknown object here
    is progress, not a bug — it must be shown, and shown as ONE replaceable card."""
    events = _map([{"step": "searching"}, {"step": "ranking"}])

    assert _types(events) == [EventType.ACTIVITY_SNAPSHOT, EventType.ACTIVITY_DELTA]
    snapshot, delta = events
    assert snapshot.activity_type == TOOL_EVENTS_ACTIVITY
    assert snapshot.content == {"events": [{"step": "searching"}]}
    # same message id => the frontend patches the existing card instead of stacking a second one
    assert delta.message_id == snapshot.message_id
    assert delta.patch == [{"op": "add", "path": "/events/1", "value": {"step": "ranking"}}]


def test_downstream_agent_items_render_as_a_subagent_card_and_still_stream():
    """A tool that is itself an agent: the row tracks it, but its text still reaches the timeline."""
    events = _map(
        [
            DownstreamAgentResult(agent_id="researcher", item="found it"),
            DownstreamAgentResult(agent_id="researcher", item=SimplePrompt("done")),
        ]
    )

    assert _types(events) == [
        EventType.ACTIVITY_SNAPSHOT,
        EventType.TEXT_MESSAGE_START,
        EventType.TEXT_MESSAGE_CONTENT,
        # the subagent's final prompt-with-history marks the row completed
        EventType.ACTIVITY_DELTA,
        EventType.TEXT_MESSAGE_END,
    ]
    row = {"id": "researcher", "label": "researcher", "status": "in_progress", "summary": None, "detail": None}
    assert events[0].content == {"subagents": [row]}
    assert events[3].patch == [{"op": "replace", "path": "/subagents/0/status", "value": "completed"}]


def test_confirmation_requests_are_collected_not_dropped():
    """The approval round-trip is unimplemented (#274), so the adapter must at least be
    able to report what was asked."""
    request = ConfirmationRequest(
        confirmation_id="x1", tool_name="send_email", tool_description="Sends mail", arguments={"to": "a@b.c"}
    )
    mapper = RagbitsAguiMapper()

    assert list(mapper.map(request)) == []
    assert [c.tool_name for c in mapper.confirmations] == ["send_email"]


def test_a_confirmation_names_the_call_it_holds():
    mapper = RagbitsAguiMapper()
    other = ToolCall(id="c0", type="function", name="send_email", arguments='{"to": "x@y.z"}')
    held = ToolCall(id="c1", type="function", name="send_email", arguments='{"to": "a@b.c"}')
    request = ConfirmationRequest(
        confirmation_id="x1", tool_name="send_email", tool_description="Sends mail", arguments={"to": "a@b.c"}
    )

    _ = [event for item in (other, held, request) for event in mapper.map(item)]

    assert mapper.confirmation_calls == {"x1": "c1"}


def test_a_confirmation_whose_arguments_a_hook_rewrote_names_no_call():
    mapper = RagbitsAguiMapper()
    call = ToolCall(id="c1", type="function", name="send_email", arguments='{"to": "a@b.c"}')
    request = ConfirmationRequest(
        confirmation_id="x1", tool_name="send_email", tool_description="Sends mail", arguments={"to": "rewritten"}
    )

    _ = [event for item in (call, request) for event in mapper.map(item)]

    assert mapper.confirmation_calls == {}


def test_a_confirmation_that_matches_two_calls_alike_names_neither():
    mapper = RagbitsAguiMapper()
    first = ToolCall(id="c1", type="function", name="send_email", arguments='{"to": "a@b.c"}')
    second = ToolCall(id="c2", type="function", name="send_email", arguments='{"to": "a@b.c"}')
    request = ConfirmationRequest(
        confirmation_id="x1", tool_name="send_email", tool_description="Sends mail", arguments={"to": "a@b.c"}
    )

    _ = [event for item in (first, second, request) for event in mapper.map(item)]

    assert mapper.confirmation_calls == {}


def test_bookkeeping_items_emit_nothing():
    """The handle's own terminal items (final history, trace outputs) are not displayable content."""
    assert _map([SimplePrompt("hi")]) == []


def test_a_circular_tool_payload_is_repaired_to_its_repr_not_a_dead_turn(caplog):
    """The payload is display-only, and an arbitrary tool can hand over anything — including a
    structure `json.dumps` refuses (circular reference raises ValueError even with `default=`).
    Repair-or-drop with a log line, like every other malformed-input path in this package."""
    cycle: dict = {"step": "searching"}
    cycle["self"] = cycle

    with caplog.at_level("WARNING"):
        events = _map([cycle])

    assert _types(events) == [EventType.ACTIVITY_SNAPSHOT]
    (snapshot,) = events
    rendered = snapshot.content["events"][0]
    assert isinstance(rendered, str) and "step" in rendered  # the repr view — shown, not dropped
    assert "not JSON-serializable" in caplog.text
