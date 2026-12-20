"""The adapter driving a **real** ``ragbits.agents.Agent`` — no stub, no network, no API key.

Every other ragbits adapter test drives ``_StubAgent``, which models what the adapter *expects* v1
to do. That is fast and it is blind: the first time a real ``Agent`` ran through this adapter it
turned up two bugs in v1's most idiomatic shape (a structured ``Prompt`` class) that no stub could
have modelled — v1 rebuilds its prompt from its own config on every turn, and how it merges that
with the history it is handed differs per prompt shape.

So these tests give up the stub and pay for the real thing: a scripted :class:`FakeLLM` stands in
for the model, and everything above it — ``Agent``, ``HookManager``, ``Prompt``, the tool loop,
``AgentResultStreaming`` — is v1's own code.

The load-bearing assertion is :func:`test_a_prompt_class_agent_does_not_accumulate_system_messages`:
v1 *prepends* a ``Prompt`` class's system message to whatever history it is given, so storing that
message means the next turn is handed two, then three, then four. The adapter therefore stores
conversation only, never the agent's instructions.
"""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from typing import Any

import pytest
import rb2
from ag_ui.core import EventType, RunAgentInput
from memory_helpers import memory_full
from pydantic import BaseModel
from ragbits.agents import Agent
from ragbits.agents.hooks import create_confirmation_hook
from ragbits.core.llms.base import LLM, LLMOptions
from ragbits.core.prompt import Prompt
from rb2.adapters.ragbits import RagbitsAgentAdapter, RagbitsFunctionAdapter, prepare_agent, run_context
from rb2.core.adapter import TurnContext
from rb2.core.registration import build_adapters_for

USAGE = {"usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}}
#: What an exhausted script falls back to — billed, so a caller that cannot know how many calls it
#: will make (compaction windows) still gets realistic usage back.
_DEFAULT_CHUNKS = [{"response": "done"}, USAGE]


class FakeOptions(LLMOptions):
    pass


class FakeLLM(LLM[FakeOptions]):
    """A scripted model: ``script`` is one list of chunk dicts per call the agent makes.

    The chunk shape is v1's own wire contract for ``_call_streaming`` — ``{"response": str}``,
    ``{"reasoning": True, "response": str}``, ``{"tool_calls": [...]}``, ``{"usage": {...}}`` —
    so the whole of ``LLM._stream_internal`` (which turns those into ``str`` / ``Reasoning`` /
    ``ToolCall`` / ``Usage`` items) runs for real above it.
    """

    options_cls = FakeOptions

    def __init__(self, script: list[list[dict]]) -> None:
        super().__init__("fake/model-1")
        self.script = list(script)
        #: The rendered chat the model was handed, per call — what the agent actually sent.
        self.seen_prompts: list[list[dict]] = []

    def get_model_id(self) -> str:
        return "fake/model-1"

    def get_estimated_cost(self, prompt_tokens: int, completion_tokens: int) -> float:
        return 0.001 * (prompt_tokens + completion_tokens)

    def count_tokens(self, prompt: Any) -> int:
        return 10

    async def _call(self, prompt, options, tools=None, tool_choice=None) -> list[dict]:
        self.seen_prompts.append(list(prompt[0].chat))
        chunks = self.script.pop(0) if self.script else _DEFAULT_CHUNKS
        text = "".join(c.get("response", "") for c in chunks if not c.get("reasoning"))
        usage = next((c["usage"] for c in chunks if "usage" in c), None)
        # `throughput` is what LiteLLM reports and what ragbits divides by; a stub that omits it
        # makes generate_with_metadata raise ZeroDivisionError. Supplying it keeps this harness
        # honest about the common case rather than papering over the uncommon one.
        return [{"response": text, "usage": usage, "throughput": 0.01}]

    async def _call_streaming(self, prompt, options, tools=None, tool_choice=None) -> AsyncGenerator[dict, None]:
        self.seen_prompts.append(list(prompt.chat))
        chunks = self.script.pop(0) if self.script else _DEFAULT_CHUNKS

        async def gen() -> AsyncGenerator[dict, None]:
            for chunk in chunks:
                yield chunk

        return gen()


def weather(city: str) -> str:
    """Get the weather for a city.

    Args:
        city: the city to look up
    """
    return f"18C in {city}"


BOOKED: list[tuple] = []


def book(airline: str) -> str:
    """Book a flight. Spends money.

    Args:
        airline: the airline
    """
    BOOKED.append((airline,))
    return f"booked {airline}"


class QuestionInput(BaseModel):
    question: str


class QuestionPrompt(Prompt[QuestionInput, str]):
    system_prompt = "You are a QA bot."
    user_prompt = "{{ question }}"


def _run_input(text: str = "hi", resume: list[dict] | None = None, content: Any = None) -> RunAgentInput:
    return RunAgentInput.model_validate(
        {
            "threadId": "t1",
            "runId": "r1",
            "messages": [{"id": "u1", "role": "user", "content": content if content is not None else text}],
            "tools": [],
            "context": [],
            "state": None,
            "forwardedProps": {},
            "resume": resume,
        }
    )


def _ctx(run_input: RunAgentInput | None = None, memory: bytes | None = None) -> TurnContext:
    return TurnContext(tenant_id="t", conversation_id="c1", run_input=run_input or _run_input(), memory=memory)


async def _collect(adapter, ctx) -> list:
    return [event async for event in adapter.stream(ctx)]


def _roles(memory: bytes | None) -> list[str]:
    return [m.get("role") for m in json.loads(memory)] if memory else []


# --- the str-prompt shape ---------------------------------------------------------------------


async def test_a_string_prompt_agent_remembers_across_turns():
    llm = FakeLLM([[{"response": "Hi there."}, USAGE], [{"response": "Second."}, USAGE]])
    adapter = RagbitsAgentAdapter(agent_factory=lambda: Agent(llm=llm, prompt="Be terse."))

    first = _ctx(_run_input("hello"))
    await _collect(adapter, first)
    second = _ctx(_run_input("and again?"), memory=memory_full(first))
    await _collect(adapter, second)

    # the model really was handed the whole conversation, reconstructed from stored memory alone
    assert llm.seen_prompts[-1] == [
        {"role": "system", "content": "Be terse."},
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "Hi there."},
        {"role": "user", "content": "and again?"},
    ]
    # ...and only the new exchange was journalled
    assert [json.loads(e) for e in second.memory_outcome.entries] == [
        [{"role": "user", "content": "and again?"}, {"role": "assistant", "content": "Second."}]
    ]


async def test_stored_memory_holds_conversation_not_the_agents_instructions():
    """The agent rebuilds its system prompt from its own config every turn, so storing a copy is
    redundant — and for a ``Prompt``-class agent actively harmful (see the next test)."""
    llm = FakeLLM([[{"response": "Hi."}, USAGE]])
    adapter = RagbitsAgentAdapter(agent_factory=lambda: Agent(llm=llm, prompt="Be terse."))

    ctx = _ctx()
    await _collect(adapter, ctx)

    assert "system" not in _roles(memory_full(ctx))
    assert _roles(memory_full(ctx)) == ["user", "assistant"]
    # the model still sees the instructions — the agent supplies them
    assert llm.seen_prompts[-1][0] == {"role": "system", "content": "Be terse."}


# --- the Prompt-class shape (v1's structured-prompt pattern) -------------------------------------


async def test_a_prompt_class_agent_does_not_accumulate_system_messages():
    """v1 *prepends* a Prompt class's system message to the history it is handed, so a stored copy
    compounds: turn 2 gets two, turn 3 three, turn 4 four — paid for on every request, forever."""
    llm = FakeLLM([[{"response": f"A{i}"}, USAGE] for i in range(1, 6)])

    async def fn(user_input, agui_history, agent_history, user_context, settings):
        agent = prepare_agent(Agent(llm=llm, prompt=QuestionPrompt), agent_history)
        handle = agent.run_streaming(QuestionInput(question=user_input))
        async for item in handle:
            yield item
        yield handle

    adapter = RagbitsFunctionAdapter(fn=fn)
    memory = None
    for turn in range(4):
        ctx = _ctx(_run_input(f"q{turn}"), memory=memory)
        await _collect(adapter, ctx)
        memory = memory_full(ctx)
        assert _roles(memory).count("system") == 0, f"turn {turn} stored the agent's instructions"

    # and the model is handed exactly one system message on the final turn
    assert [m["role"] for m in llm.seen_prompts[-1]].count("system") == 1
    # the conversation itself is intact: four questions, three prior answers
    assert _roles(memory).count("user") == 4


async def test_a_prompt_class_agent_still_remembers():
    """The counterpart to the test above — stripping instructions must not strip the conversation."""
    llm = FakeLLM([[{"response": "A1"}, USAGE], [{"response": "A2"}, USAGE]])

    async def fn(user_input, agui_history, agent_history, user_context, settings):
        agent = prepare_agent(Agent(llm=llm, prompt=QuestionPrompt), agent_history)
        handle = agent.run_streaming(QuestionInput(question=user_input))
        async for item in handle:
            yield item
        yield handle

    adapter = RagbitsFunctionAdapter(fn=fn)
    first = _ctx(_run_input("first"))
    await _collect(adapter, first)
    second = _ctx(_run_input("second"), memory=memory_full(first))
    await _collect(adapter, second)

    rendered = llm.seen_prompts[-1]
    assert {"role": "user", "content": "first"} in rendered
    assert {"role": "assistant", "content": "A1"} in rendered
    assert rendered[-1] == {"role": "user", "content": "second"}


async def test_the_class_adapter_refuses_a_prompt_class_agent_readably():
    """``Prompt.__init__`` rejects *any* string input, so the class adapter cannot drive this shape
    from a chat message alone. Failing with the fix named beats v1's opaque ValueError."""
    llm = FakeLLM([[{"response": "A"}, USAGE]])
    adapter = RagbitsAgentAdapter(agent_factory=lambda: Agent(llm=llm, prompt=QuestionPrompt))

    with pytest.raises(TypeError, match="input_factory"):
        await _collect(adapter, _ctx())


@pytest.mark.parametrize("instance", [False, True])
async def test_direct_registration_refuses_prompts_that_cannot_take_text_and_history(instance):
    llm = FakeLLM([])
    prompt = QuestionPrompt(QuestionInput(question="fixed")) if instance else QuestionPrompt
    app = rb2.create_app().add_agent(factory=lambda: Agent(llm=llm, prompt=prompt), name="qa", framework="ragbits")
    with pytest.raises(TypeError, match="qa.*@app.agent"):
        await _collect(build_adapters_for(app.agents())["qa"], _ctx())
    assert not llm.seen_prompts


async def test_an_input_factory_lets_the_class_adapter_serve_a_prompt_class_agent():
    llm = FakeLLM([[{"response": "Paris."}, USAGE]])
    adapter = RagbitsAgentAdapter(
        agent_factory=lambda: Agent(llm=llm, prompt=QuestionPrompt),
        input_factory=lambda text: QuestionInput(question=text),
    )

    ctx = _ctx(_run_input("capital of France?"))
    events = await _collect(adapter, ctx)

    assert next(e for e in events if e.type == EventType.TEXT_MESSAGE_CONTENT).delta == "Paris."
    assert llm.seen_prompts[-1][-1] == {"role": "user", "content": "capital of France?"}
    assert _roles(memory_full(ctx)) == ["user", "assistant"]


# --- the real tool loop -----------------------------------------------------------------------


async def test_a_real_tool_call_streams_and_lands_in_memory():
    llm = FakeLLM(
        [
            [
                {"response": "Checking. "},
                {
                    "tool_calls": [
                        {"id": "c1", "type": "function", "name": "weather", "arguments": '{"city": "Lisbon"}'}
                    ]
                },
                USAGE,
            ],
            [{"response": "It is 18C."}, USAGE],
        ]
    )
    adapter = RagbitsAgentAdapter(agent_factory=lambda: Agent(llm=llm, prompt="Terse.", tools=[weather]))

    ctx = _ctx(_run_input("weather in Lisbon?"))
    events = await _collect(adapter, ctx)

    assert [e.type for e in events].count(EventType.TOOL_CALL_RESULT) == 1
    assert next(e for e in events if e.type == EventType.TOOL_CALL_RESULT).content == "18C in Lisbon"
    # v1 records the call and its result in history, so the next turn knows the tool already ran
    assert _roles(memory_full(ctx)) == ["user", "assistant", "tool", "assistant"]
    # both model calls are billed (usage accumulates across the tool loop)
    assert len(ctx.llm_calls) == 2
    assert ctx.usage["tool_calls"] == 1


# --- confirmation, driven by v1's own hook ------------------------------------------------------


@pytest.mark.parametrize("via_app", [False, True])
async def test_confirmation_asks_then_runs_once_approved(via_app):
    """The whole point of the round-trip: the tool must NOT run on the ask turn and MUST run on the
    resume, with v1's deterministic id carrying the approval across."""
    BOOKED.clear()
    call = {"tool_calls": [{"id": "c1", "type": "function", "name": "book", "arguments": '{"airline": "LOT"}'}]}

    def adapter(llm):
        def build():
            return Agent(llm=llm, prompt="Terse.", tools=[book], hooks=[create_confirmation_hook(tool_names=["book"])])

        if via_app:
            app = rb2.create_app().add_agent(factory=build, name="travel", framework="ragbits")
            return build_adapters_for(app.agents())["travel"]
        return RagbitsAgentAdapter(agent_factory=build)

    ask_llm = FakeLLM([[call, USAGE], [{"response": "I need your OK."}, USAGE]])
    ask = _ctx(_run_input("book LOT"))
    events = await _collect(adapter(ask_llm), ask)

    assert BOOKED == []  # the tool was gated, not run
    outcome = next(e for e in events if e.type == EventType.RUN_FINISHED).outcome
    assert outcome.interrupts[0].reason == "tool_call"
    assert outcome.interrupts[0].metadata["tool_name"] == "book"
    # an interrupted turn must leave the conversation where it was, or the resume run would believe
    # the tool had already answered and never re-issue it
    assert memory_full(ask) is None
    assert ask.llm_calls  # the attempt still cost tokens

    resume_llm = FakeLLM([[call, USAGE], [{"response": "Booked."}, USAGE]])
    resumed = _ctx(
        _run_input(
            "book LOT",
            resume=[{"interruptId": outcome.interrupts[0].id, "status": "resolved", "payload": {"approved": True}}],
        )
    )
    events = await _collect(adapter(resume_llm), resumed)

    assert BOOKED == [("LOT",)]  # approved, and actually executed
    assert next(e for e in events if e.type == EventType.RUN_FINISHED).outcome is None
    assert memory_full(resumed) is not None


async def test_a_declined_confirmation_does_not_run_the_tool():
    BOOKED.clear()
    call = {"tool_calls": [{"id": "c1", "type": "function", "name": "book", "arguments": '{"airline": "LOT"}'}]}
    llm = FakeLLM([[call, USAGE], [{"response": "Cancelled."}, USAGE]])
    adapter = RagbitsAgentAdapter(
        agent_factory=lambda: Agent(
            llm=llm, prompt="Terse.", tools=[book], hooks=[create_confirmation_hook(tool_names=["book"])]
        )
    )

    ctx = _ctx(_run_input("book LOT", resume=[{"interruptId": "whatever", "status": "cancelled"}]))
    await _collect(adapter, ctx)

    assert BOOKED == []


async def test_run_context_carries_the_approval_into_a_registered_function():
    BOOKED.clear()
    call = {"tool_calls": [{"id": "c1", "type": "function", "name": "book", "arguments": '{"airline": "LOT"}'}]}
    llm = FakeLLM([[call, USAGE], [{"response": "Booked."}, USAGE]])

    async def fn(user_input, agui_history, agent_history, user_context, settings):
        agent = prepare_agent(
            Agent(llm=llm, prompt="Terse.", tools=[book], hooks=[create_confirmation_hook(tool_names=["book"])]),
            agent_history,
        )
        handle = agent.run_streaming(user_input, context=run_context())
        async for item in handle:
            yield item
        yield handle

    # a confirmation id the hook will compute for exactly this call
    from ragbits.agents import AgentRunContext
    from ragbits.agents.hooks import HookManager
    from ragbits.core.llms.base import ToolCall

    manager = HookManager([create_confirmation_hook(tool_names=["book"])])
    _, request = await manager.execute_pre_tool(
        ToolCall(id="c1", type="function", name="book", arguments='{"airline": "LOT"}'), AgentRunContext()
    )

    ctx = _ctx(
        _run_input(
            "book LOT",
            resume=[{"interruptId": request.confirmation_id, "status": "resolved", "payload": {"approved": True}}],
        )
    )
    await _collect(RagbitsFunctionAdapter(fn=fn), ctx)

    assert BOOKED == [("LOT",)]


# --- uploads ------------------------------------------------------------------------------------


async def test_an_upload_reaches_the_model_as_multimodal_content():
    llm = FakeLLM([[{"response": "A cat."}, USAGE]])
    adapter = RagbitsAgentAdapter(agent_factory=lambda: Agent(llm=llm, prompt="Terse."))

    ctx = _ctx(
        _run_input(
            content=[
                {"type": "text", "text": "what is this?"},
                {"type": "image", "source": {"type": "data", "value": "QUFB", "mimeType": "image/png"}},
            ]
        )
    )
    await _collect(adapter, ctx)

    rendered = llm.seen_prompts[-1]
    image_message = next(m for m in rendered if isinstance(m["content"], list))
    assert image_message["content"][0]["image_url"]["url"] == "data:image/png;base64,QUFB"
    # v1's run_streaming takes a str, so the text rides the input and the file rides the history
    assert rendered[-1] == {"role": "user", "content": "what is this?"}
