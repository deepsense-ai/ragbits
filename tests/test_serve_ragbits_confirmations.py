"""Tool confirmation: ragbits v1's approval protocol ↔ AG-UI run interrupts.

The round-trip spans three things that can each be individually right and still not work together:
the interrupt the client renders, the approvals fed back into v1's run context, and the memory rule
that lets a resume run re-issue the tool call at all. These drive both adapter shapes plus a real
v1 ``Agent`` with a real confirmation hook, so the deterministic-id behaviour the whole design
rests on is exercised rather than assumed.
"""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator

import pytest
from ag_ui.core import EventType, RunAgentInput
from ag_ui.core.types import AssistantMessage as AguiAssistantMessage
from ag_ui.core.types import UserMessage as AguiUserMessage
from memory_helpers import memory_full
from ragbits.agents.confirmation import ConfirmationRequest
from ragbits.chat.interface import ChatInterface
from ragbits.chat.interface.types import ChatContext, ConfirmationRequestContent, ConfirmationRequestResponse
from rb2.adapters.ragbits import RagbitsAgentAdapter, RagbitsChatAdapter, RagbitsFunctionAdapter, run_context
from rb2.adapters.ragbits.confirmations import confirmations_from_resume, unanswered_user_text
from rb2.core.adapter import NoMemory, NoMemoryReason, TurnContext

from .test_serve_ragbits_adapter import _handle, _StubAgent, _usage

_REQUEST = ConfirmationRequest.model_validate(
    {
        "tool_call_id": "t1",
        "confirmation_id": "c-1",
        "tool_name": "send_email",
        "tool_description": "Sends an email on your behalf",
        "arguments": {"to": "a@b.c"},
    }
)


def _run_input(*, text: str | None = "book it", resume: list[dict] | None = None) -> RunAgentInput:
    return RunAgentInput(
        thread_id="t1",
        run_id="r1",
        messages=[AguiUserMessage(id="u1", role="user", content=text)] if text is not None else [],
        tools=[],
        context=[],
        state=None,
        forwarded_props=None,
        resume=resume,
    )


def _ctx(run_input: RunAgentInput, memory: bytes | None = None) -> TurnContext:
    return TurnContext(tenant_id="t", conversation_id="c1", run_input=run_input, memory=memory)


async def _collect(adapter, ctx) -> list:
    return [event async for event in adapter.stream(ctx)]


# --- the resume translation -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_interrupt_names_the_tool_call_it_holds():
    from ragbits.core.llms.base import ToolCall

    call = ToolCall(id="t1", type="function", name="send_email", arguments='{"to": "a@b.c"}')
    agent = _StubAgent(
        _handle([call, _REQUEST, "I need your approval first."], [{"role": "assistant", "content": "ok"}])
    )

    events = await _collect(RagbitsAgentAdapter(agent_factory=lambda: agent), _ctx(_run_input()))

    finished = next(e for e in events if e.type == EventType.RUN_FINISHED)
    (interrupt,) = finished.outcome.interrupts
    assert interrupt.tool_call_id == "t1"


@pytest.mark.parametrize(
    ("entry", "confirmed"),
    [
        ({"interruptId": "c-1", "status": "resolved", "payload": {"approved": True}}, True),
        ({"interruptId": "c-1", "status": "resolved", "payload": {"approved": False}}, False),
        # answered, just not approved — must NOT read as "no answer", or the same question repeats
        ({"interruptId": "c-1", "status": "cancelled"}, False),
        ({"interruptId": "c-1", "status": "resolved"}, False),
        # a payload that is not a dict at all (the wire type is open) — it does not say `approved`,
        # and raising on it mid-turn, after RUN_STARTED, is not an option
        ({"interruptId": "c-1", "status": "resolved", "payload": "yes"}, False),
        ({"interruptId": "c-1", "status": "resolved", "payload": [1]}, False),
        ({"interruptId": "c-1", "status": "resolved", "payload": 1}, False),
    ],
)
def test_every_resume_entry_becomes_an_answer(entry, confirmed):
    assert confirmations_from_resume(_run_input(resume=[entry])) == [{"confirmation_id": "c-1", "confirmed": confirmed}]


def test_no_resume_entries_means_no_answers():
    assert confirmations_from_resume(_run_input()) == []


def test_the_unanswered_question_is_read_off_the_replayed_messages():
    """``last_user_message`` refuses this on a resume; it is safe here only because
    the interrupted turn stored no memory, so the replay is the only copy left."""
    assert unanswered_user_text(_run_input(text="book it")) == "book it"
    assert unanswered_user_text(_run_input(text=None)) == ""


def test_the_question_is_found_behind_the_assistants_summary():
    """The shape the real client actually sends on a resume.

    An interrupted turn ends with v1's text-only summary, and ``ChatStore.startRun`` replays the
    whole conversation — so the trailing message is that assistant text, not the question. Reading
    only the tail returned "", and because the interrupted turn also stores no memory the resume
    run had neither input nor history: the approved tool was never re-issued.
    """
    run_input = RunAgentInput(
        thread_id="t1",
        run_id="r2",
        messages=[
            AguiUserMessage(id="u1", role="user", content="book it"),
            AguiAssistantMessage(id="a1", role="assistant", content="I need confirmation before booking."),
        ],
        tools=[],
        context=[],
        state=None,
        forwarded_props=None,
        resume=[{"interrupt_id": "x", "status": "resolved", "payload": {"approved": True}}],
    )

    assert unanswered_user_text(run_input) == "book it"


def test_a_replay_with_no_user_message_at_all_is_empty():
    run_input = RunAgentInput(
        thread_id="t1",
        run_id="r2",
        messages=[AguiAssistantMessage(id="a1", role="assistant", content="only me")],
        tools=[],
        context=[],
        state=None,
        forwarded_props=None,
    )

    assert unanswered_user_text(run_input) == ""


# --- the agent adapter ------------------------------------------------------------------------------


async def test_a_pending_confirmation_finishes_the_run_as_an_interrupt():
    agent = _StubAgent(_handle([_REQUEST, "I need your approval first."], [{"role": "assistant", "content": "ok"}]))

    events = await _collect(RagbitsAgentAdapter(agent_factory=lambda: agent), _ctx(_run_input()))

    finished = next(e for e in events if e.type == EventType.RUN_FINISHED)
    assert finished.outcome.type == "interrupt"
    (interrupt,) = finished.outcome.interrupts
    assert interrupt.id == "c-1"
    assert interrupt.reason == "tool_call"
    # exactly the frontend's ConfirmationInterruptMetadata shape
    assert interrupt.metadata == {
        "tool_name": "send_email",
        "tool_description": "Sends an email on your behalf",
        "arguments": {"to": "a@b.c"},
    }


async def test_an_interrupted_turn_stores_no_memory_but_still_records_its_cost():
    """v1 appends a "⏳ Awaiting user confirmation" tool result; storing it would tell the resume
    run the tool had already answered, so it would never re-issue the call."""
    prior = [{"role": "user", "content": "earlier"}]
    agent = _StubAgent(
        _handle(
            [_REQUEST],
            [*prior, {"role": "assistant", "content": "⏳ Awaiting user confirmation"}],
            _usage(),
        )
    )

    ctx = _ctx(_run_input(), memory=json.dumps(prior).encode())
    await _collect(RagbitsAgentAdapter(agent_factory=lambda: agent), ctx)

    assert ctx.memory_outcome == NoMemory(reason=NoMemoryReason.WITHHELD)
    assert len(ctx.llm_calls) == 1  # the attempt cost real tokens


async def test_a_resume_run_feeds_the_answer_back_and_recovers_the_question():
    agent = _StubAgent(_handle(["sent"], [{"role": "assistant", "content": "sent"}], _usage()))
    resume = [{"interruptId": "c-1", "status": "resolved", "payload": {"approved": True}}]

    ctx = _ctx(_run_input(text="book it", resume=resume))
    await _collect(RagbitsAgentAdapter(agent_factory=lambda: agent), ctx)

    assert agent.seen_confirmations == [{"confirmation_id": "c-1", "confirmed": True}]
    # the question is not in memory (the interrupted turn stored none), so it comes off the replay
    assert agent.seen_input == "book it"
    # a completed resume turn journals normally again
    assert memory_full(ctx) is not None


async def test_an_ordinary_turn_finishes_without_an_outcome():
    agent = _StubAgent(_handle(["hi"], [{"role": "assistant", "content": "hi"}], _usage()))

    events = await _collect(RagbitsAgentAdapter(agent_factory=lambda: agent), _ctx(_run_input()))

    assert next(e for e in events if e.type == EventType.RUN_FINISHED).outcome is None


# --- the function adapter ---------------------------------------------------------------------------


async def test_run_context_carries_the_turns_approvals_into_a_registered_function():
    """The five-argument agent-function contract is core's and framework-neutral, so v1's approvals
    reach the function through ``run_context()`` instead of a sixth argument."""
    seen: dict = {}

    async def fn(user_input, agui_history, agent_history, user_context, settings):
        seen["input"] = user_input
        seen["confirmations"] = list(run_context().tool_confirmations)
        handle = _handle(["sent"], [{"role": "assistant", "content": "sent"}], _usage())
        async for item in handle:
            yield item
        yield handle

    resume = [{"interruptId": "c-1", "status": "resolved", "payload": {"approved": True}}]
    await _collect(RagbitsFunctionAdapter(fn=fn), _ctx(_run_input(text="book it", resume=resume)))

    assert seen["confirmations"] == [{"confirmation_id": "c-1", "confirmed": True}]
    assert seen["input"] == "book it"


async def test_returning_a_v1_stream_carries_confirmations_memory_and_usage():
    from rb2.adapters.ragbits import stream_run

    history = [{"role": "assistant", "content": "sent"}]

    def send(user_input):
        assert user_input == "book it"
        assert list(run_context().tool_confirmations) == [{"confirmation_id": "c-1", "confirmed": True}]
        return stream_run(_handle(["sent"], history, _usage()))

    resume = [{"interruptId": "c-1", "status": "resolved", "payload": {"approved": True}}]
    ctx = _ctx(_run_input(text="book it", resume=resume))
    events = await _collect(RagbitsFunctionAdapter(fn=send), ctx)
    assert events[-1].type == EventType.RUN_FINISHED
    assert json.loads(memory_full(ctx)) == history
    assert ctx.usage["output_tokens"] == 5


async def test_run_context_is_empty_outside_a_served_turn():
    """The same agent code has to run standalone, where nothing published approvals."""
    assert run_context().tool_confirmations == []


async def test_the_function_shape_also_withholds_memory_on_an_interrupt():
    async def fn(user_input, agui_history, agent_history, user_context, settings):
        handle = _handle([_REQUEST], [{"role": "assistant", "content": "⏳"}], _usage())
        async for item in handle:
            yield item
        yield handle

    ctx = _ctx(_run_input())
    events = await _collect(RagbitsFunctionAdapter(fn=fn), ctx)

    assert memory_full(ctx) is None
    assert next(e for e in events if e.type == EventType.RUN_FINISHED).outcome.interrupts[0].id == "c-1"


# --- a real v1 agent, with a real confirmation hook --------------------------------------------------


async def test_a_real_v1_hook_asks_once_and_runs_once_approved():
    """The design rests on v1's id being a deterministic hash of hook + tool + arguments: the
    re-run must reproduce it, or the user is asked forever. This exercises the real HookManager."""
    from ragbits.agents import AgentRunContext
    from ragbits.agents.hooks import HookManager, create_confirmation_hook
    from ragbits.core.llms.base import ToolCall

    manager = HookManager([create_confirmation_hook(tool_names=["send_email"])])
    call = ToolCall(id="t1", type="function", name="send_email", arguments='{"to": "a@b.c"}')

    _, request = await manager.execute_pre_tool(call, AgentRunContext())
    assert request is not None and request.tool_name == "send_email"

    # the same call, now answered — the id must match what was asked
    answered = AgentRunContext(tool_confirmations=[{"confirmation_id": request.confirmation_id, "confirmed": True}])
    result, second = await manager.execute_pre_tool(call, answered)
    assert second is None
    assert result.decision == "pass"

    declined = AgentRunContext(tool_confirmations=[{"confirmation_id": request.confirmation_id, "confirmed": False}])
    result, third = await manager.execute_pre_tool(call, declined)
    assert third is None
    assert result.decision == "deny"


# --- the ChatInterface path ---------------------------------------------------------------------------


class Guarded(ChatInterface):
    """Asks the first time, acts once the answer arrives — the ChatInterface-side shape of the loop."""

    async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
        answers = {c["confirmation_id"]: c["confirmed"] for c in context.tool_confirmations or []}
        if "c-1" not in answers:
            yield self.create_text_response("I need your approval first.")
            yield ConfirmationRequestResponse(content=ConfirmationRequestContent(confirmation_request=_REQUEST))
            return
        yield self.create_text_response("sent" if answers["c-1"] else "cancelled")


async def test_chat_interface_confirmation_round_trip():
    asked = _ctx(_run_input())
    events = await _collect(RagbitsChatAdapter(interface=Guarded()), asked)

    finished = next(e for e in events if e.type == EventType.RUN_FINISHED)
    assert finished.outcome.interrupts[0].metadata["tool_name"] == "send_email"
    # the text-only stand-in is not the answer, so it must not become the conversation's memory
    assert memory_full(asked) is None

    resume = [{"interruptId": "c-1", "status": "resolved", "payload": {"approved": True}}]
    answered = _ctx(_run_input(text="book it", resume=resume))
    events = await _collect(RagbitsChatAdapter(interface=Guarded()), answered)

    assert next(e for e in events if e.type == EventType.TEXT_MESSAGE_CONTENT).delta == "sent"
    assert next(e for e in events if e.type == EventType.RUN_FINISHED).outcome is None
    # the completed exchange journals the question it recovered from the replay
    assert json.loads(memory_full(answered)) == [
        {"role": "user", "content": "book it"},
        {"role": "assistant", "content": "sent"},
    ]


async def test_a_chat_confirmation_resume_keeps_the_uploaded_file():
    """Upload a file → the gated tool asks → approve: the rerun must still see the attachment.

    On a resume the trailing replayed message is v1's assistant summary, so reading only the tail
    finds no attachment — the approved rerun then executed with no file in history and the upload
    was permanently absent from the interface's memory. The chat path takes the same backward walk
    as the agent adapters (``uploads._resumed_attachment_parts``)."""
    import base64

    payload = base64.b64encode(b"BYTES").decode()

    class Recording(Guarded):
        def __init__(self) -> None:
            super().__init__()
            self.seen_history: list[dict] | None = None

        async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
            self.seen_history = list(history)
            async for response in super().chat(message, history, context):
                yield response

    run_input = RunAgentInput.model_validate(
        {
            "threadId": "t1",
            "runId": "r1",
            "state": None,
            "messages": [
                {
                    "id": "u1",
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "book it"},
                        {"type": "image", "source": {"type": "data", "value": payload, "mimeType": "image/png"}},
                    ],
                },
                {"id": "a1", "role": "assistant", "content": "I need your approval first."},
            ],
            "tools": [],
            "context": [],
            "forwardedProps": {},
            "resume": [{"interruptId": "c-1", "status": "resolved", "payload": {"approved": True}}],
        }
    )
    interface = Recording()
    ctx = _ctx(run_input)

    events = await _collect(RagbitsChatAdapter(interface=interface), ctx)

    assert next(e for e in events if e.type == EventType.TEXT_MESSAGE_CONTENT).delta == "sent"
    expected_part = {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{payload}"}}
    assert interface.seen_history == [{"role": "user", "content": [expected_part]}]
    # the file is part of the conversation the next turn continues from, not just this rerun's view
    stored = json.loads(memory_full(ctx))
    assert stored[0] == {"role": "user", "content": [expected_part]}


@pytest.mark.parametrize("in_context", [False, True])
async def test_a_confirmation_resume_offers_the_replayed_file_to_the_upload_handler(in_context):
    """The handler gate is on every file the rerun answers about, not only on fresh tails: a
    resume's file comes out of the replayed user message, and the handler sees it there too."""
    import base64

    payload = base64.b64encode(b"BYTES").decode()

    class Validating(Guarded):
        def __init__(self) -> None:
            super().__init__()
            self.upload_handler = self.validate
            self.validated: list[str] = []

        async def validate(self, upload) -> None:
            self.validated.append(upload.content_type)

    run_input = RunAgentInput.model_validate(
        {
            "threadId": "t1",
            "runId": "r1",
            "state": None,
            "messages": [
                {
                    "id": "u1",
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "book it"},
                        {"type": "image", "source": {"type": "data", "value": payload, "mimeType": "image/png"}},
                    ],
                },
                {"id": "a1", "role": "assistant", "content": "I need your approval first."},
            ],
            "tools": [],
            "context": [],
            "forwardedProps": {},
            "resume": [{"interruptId": "c-1", "status": "resolved", "payload": {"approved": True}}],
        }
    )
    interface = Validating()

    events = await _collect(RagbitsChatAdapter(interface=interface, attachments_in_context=in_context), _ctx(run_input))

    assert next(e for e in events if e.type == EventType.TEXT_MESSAGE_CONTENT).delta == "sent"
    assert interface.validated == ["image/png"]


async def test_a_non_dict_resume_payload_reads_as_a_decline_not_a_crash():
    """`"yes"` where `{"approved": true}` belongs used to raise `AttributeError` mid-turn, after
    RUN_STARTED had already streamed. The user answered *something*, so it reads as a decline —
    the tool is denied with a visible reason and the turn completes."""
    resume = [{"interruptId": "c-1", "status": "resolved", "payload": "yes"}]
    ctx = _ctx(_run_input(text="book it", resume=resume))

    events = await _collect(RagbitsChatAdapter(interface=Guarded()), ctx)

    assert next(e for e in events if e.type == EventType.TEXT_MESSAGE_CONTENT).delta == "cancelled"
    assert next(e for e in events if e.type == EventType.RUN_FINISHED).outcome is None


async def test_chat_interface_decline_path():
    resume = [{"interruptId": "c-1", "status": "resolved", "payload": {"approved": False}}]
    ctx = _ctx(_run_input(text="book it", resume=resume))

    events = await _collect(RagbitsChatAdapter(interface=Guarded()), ctx)

    assert next(e for e in events if e.type == EventType.TEXT_MESSAGE_CONTENT).delta == "cancelled"
