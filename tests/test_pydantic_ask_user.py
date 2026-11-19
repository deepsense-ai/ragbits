"""``ask_user`` over the Pydantic AI function adapter: the agent asks on a form, the run ends on a
questionnaire interrupt, and the resume carries the answers back as the call's result.

Real AG-UI event stream through ``PydanticFunctionAdapter``; the model is a ``FunctionModel`` that
asks on its first response and echoes the tool result once it has one. No network, no DB.
"""

from __future__ import annotations

import json

from ag_ui.core import EventType, ResumeEntry, RunAgentInput, RunFinishedInterruptOutcome
from ag_ui.core.types import UserMessage as AguiUserMessage
from memory_helpers import memory_full
from pydantic_ai import Agent, DeferredToolRequests, ModelMessagesTypeAdapter
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from rb2.adapters.pydantic import (
    QUESTIONNAIRE_REASON,
    PydanticFunctionAdapter,
    ask_user_tool,
    deferred_tool_results,
)
from rb2.core.adapter import TurnContext

QUESTIONS = {
    "title": "Your trip",
    "questions": [
        {"id": "airport", "question": "Flying from?", "options": ["WAW", "KRK"]},
        {"id": "interests", "question": "Interests?", "options": ["food", "hiking", "museums"], "multiple": True},
        {"id": "budget", "question": "Budget per person?", "hint": "Rough is fine"},
    ],
}


def _model(seen: list[object]) -> FunctionModel:
    async def stream(messages: list[ModelMessage], info: AgentInfo):
        returns = [
            part
            for message in messages
            for part in getattr(message, "parts", [])
            if isinstance(part, ToolReturnPart) and part.tool_name == "ask_user"
        ]
        if not returns:
            yield {0: DeltaToolCall(name="ask_user", json_args=json.dumps(QUESTIONS), tool_call_id="ask-1")}
            return
        seen.append(returns[-1].content)
        yield "thanks"

    return FunctionModel(stream_function=stream)


def _fn(agent: Agent):
    async def fn(user_input, agui_history, agent_history, user_context, settings):
        async with agent.run_stream_events(
            user_input or None,
            message_history=agent_history,
            deferred_tool_results=deferred_tool_results(agent_history),
        ) as events:
            async for event in events:
                yield event

    return fn


def _ctx(*, run_id: str, memory: bytes | None = None, text: str | None = None, resume=None) -> TurnContext:
    messages = [AguiUserMessage(id="u1", role="user", content="plan a trip")]
    if text is not None:
        messages.append(AguiUserMessage(id="u2", role="user", content=text))
    run_input = RunAgentInput(
        thread_id="t1",
        run_id=run_id,
        messages=messages,
        tools=[],
        context=[],
        state=None,
        forwarded_props=None,
        resume=resume,
    )
    return TurnContext(tenant_id="t", conversation_id="c1", run_input=run_input, memory=memory)


async def _turn(adapter, ctx):
    return [event async for event in adapter.stream(ctx)]


def _finished(events):
    return next(event for event in events if event.type == EventType.RUN_FINISHED)


async def _asked(seen):
    agent = Agent(_model(seen), tools=[ask_user_tool()], output_type=[str, DeferredToolRequests])
    adapter = PydanticFunctionAdapter(fn=_fn(agent))
    ctx = _ctx(run_id="r1")
    events = await _turn(adapter, ctx)
    return adapter, ctx, events


async def test_a_run_that_asks_ends_on_a_questionnaire_interrupt():
    _, ctx, events = await _asked([])

    outcome = _finished(events).outcome
    assert isinstance(outcome, RunFinishedInterruptOutcome)
    [interrupt] = outcome.interrupts
    assert interrupt.id == interrupt.tool_call_id == "ask-1"
    assert interrupt.reason == QUESTIONNAIRE_REASON
    questionnaire = interrupt.metadata["questionnaire"]
    assert questionnaire["title"] == "Your trip"
    assert [q["id"] for q in questionnaire["questions"]] == ["airport", "interests", "budget"]
    assert questionnaire["questions"][1]["multiple"] is True
    # The schema a schema-rendering channel (Slack's form) collects: the same keys the web form sends.
    properties = interrupt.response_schema["properties"]
    assert properties["airport"]["enum"] == ["WAW", "KRK"]
    assert properties["interests"]["type"] == "array"
    assert set(properties) == {"airport", "airport_other", "interests", "interests_other", "budget_other"}
    # The interrupted turn keeps its memory: the call, still without a result.
    history = ModelMessagesTypeAdapter.validate_json(memory_full(ctx))
    assert isinstance(history[-1], ModelResponse) and history[-1].parts[0].tool_name == "ask_user"


async def test_a_resume_brings_the_answers_back_as_the_call_result():
    seen: list[object] = []
    adapter, first, _ = await _asked(seen)
    answers = {
        "airport": "KRK",
        "interests": ["food", "not-an-option", "museums"],
        "budget_other": "  about 2000 EUR ",
    }
    ctx = _ctx(
        run_id="r2",
        memory=memory_full(first),
        resume=[ResumeEntry(interrupt_id="ask-1", status="resolved", payload=answers)],
    )
    events = await _turn(adapter, ctx)

    assert not isinstance(_finished(events).outcome, RunFinishedInterruptOutcome)
    assert seen == [
        {
            "answered": True,
            "answers": [
                {"id": "airport", "question": "Flying from?", "answered": True, "selected": ["KRK"]},
                # Only offered options reach the model.
                {"id": "interests", "question": "Interests?", "answered": True, "selected": ["food", "museums"]},
                {"id": "budget", "question": "Budget per person?", "answered": True, "text": "about 2000 EUR"},
            ],
        }
    ]
    # The result is on the wire, so a replayed card can show the answers (the web reducer reads it).
    results = [e for e in events if e.type == EventType.TOOL_CALL_RESULT and e.tool_call_id == "ask-1"]
    assert results and json.loads(results[0].content)["answers"][0]["selected"] == ["KRK"]


async def test_a_message_instead_of_answers_resolves_the_call_unanswered():
    seen: list[object] = []
    adapter, first, _ = await _asked(seen)
    ctx = _ctx(run_id="r2", memory=memory_full(first), text="from Krakow, mostly food")
    events = await _turn(adapter, ctx)

    assert _finished(events).type == EventType.RUN_FINISHED
    assert seen[0]["answered"] is False
    assert "chat instead" in seen[0]["note"]


async def test_a_declined_form_resolves_unanswered():
    seen: list[object] = []
    adapter, first, _ = await _asked(seen)
    ctx = _ctx(
        run_id="r2",
        memory=memory_full(first),
        resume=[ResumeEntry(interrupt_id="ask-1", status="cancelled")],
    )
    await _turn(adapter, ctx)

    assert seen[0]["answered"] is False
    assert "dismissed" in seen[0]["note"]


def test_no_pending_question_means_no_deferred_results():
    assert deferred_tool_results([]) is None
    assert deferred_tool_results([ModelResponse(parts=[TextPart("hi")])]) is None
