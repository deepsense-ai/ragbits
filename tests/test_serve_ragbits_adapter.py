"""Ragbits v1 adapter tests — the serving orchestration around ``RagbitsAguiMapper``.

Both shapes are driven with a **real** ``AgentResultStreaming`` wrapped around a hand-written
generator: the handle's own bookkeeping (it swallows ``Usage``, unwraps ``ToolEvent``, assembles
``.history`` from the final prompt) is exactly what the adapter harvests, so faking it would test
the wrong thing. No LLM, no network, no database.

What these pin down is the part a mapper test cannot see: memory in and out (the round-trip that
makes a conversation remember), the journal delta vs checkpoint choice, usage accounting, and the
two failure modes that are otherwise silent — a run that dies before producing history, and a
function that forgets to yield its handle.
"""

from __future__ import annotations

import json

from ag_ui.core import EventType, RunAgentInput
from ag_ui.core.types import UserMessage as AguiUserMessage
from memory_helpers import memory_full
from ragbits.agents import AgentResultStreaming
from ragbits.core.llms.base import ToolCall, Usage, UsageItem
from ragbits.core.prompt.base import SimplePrompt
from rb2.core.adapter import (
    AdapterCut,
    AppCut,
    NoMemory,
    NoMemoryReason,
    Rewritten,
    TurnContext,
    memory_outcome_of,
)
from rb2.adapters.ragbits import RagbitsAgentAdapter, RagbitsFunctionAdapter


def _run_input(text: str = "hi", thread_id: str = "t1", run_id: str = "r1") -> RunAgentInput:
    return RunAgentInput(
        thread_id=thread_id,
        run_id=run_id,
        messages=[AguiUserMessage(id="u1", role="user", content=text)],
        tools=[],
        context=[],
        state=None,
        forwarded_props=None,
    )


def _ctx(memory: bytes | None = None) -> TurnContext:
    return TurnContext(tenant_id="t", conversation_id="c1", run_input=_run_input(), memory=memory)


def _usage(model: str = "openai/gpt-4o-mini", prompt: int = 10, completion: int = 5, cost: float = 0.002) -> Usage:
    return Usage(
        requests=[
            UsageItem(
                model=model,
                prompt_tokens=prompt,
                completion_tokens=completion,
                total_tokens=prompt + completion,
                estimated_cost=cost,
            )
        ]
    )


def _handle(chunks: list[object], history: list[dict] | None, usage: Usage | None = None) -> AgentResultStreaming:
    """A real ``AgentResultStreaming`` over ``chunks``, terminated the way a v1 run terminates.

    ``history=None`` models a run that died before yielding its prompt-with-history — the handle
    then never gets a ``.history`` at all, which is the case the adapter must not crash on.
    """

    async def generator():
        for chunk in chunks:
            yield chunk
        if usage is not None:
            yield usage
        if history is not None:
            yield SimplePrompt(list(history))

    return AgentResultStreaming(generator())


async def _collect(adapter, ctx) -> list:
    return [event async for event in adapter.stream(ctx)]


class _StubAgent:
    """Duck-typed stand-in for a v1 ``Agent``: records what the adapter injected before the run."""

    def __init__(self, handle: AgentResultStreaming) -> None:
        self._handle = handle
        self.prompt = "be brief"
        self.history: list[dict] = []
        self.keep_history = False
        self.name = "stub"
        self.seen_input: str | None = None
        self.seen_history: list[dict] | None = None
        self.seen_confirmations: list[dict] | None = None

    def run_streaming(self, user_input=None, context=None):
        self.seen_input = user_input
        self.seen_history = list(self.history)
        self.seen_confirmations = list(context.tool_confirmations) if context is not None else None
        return self._handle


# --- the function shape --------------------------------------------------------------------------


async def test_function_turn_streams_events_and_harvests_memory_and_usage():
    history = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]

    async def fn(user_input, agui_history, agent_history, user_context, settings):
        handle = _handle(["hel", "lo"], history, _usage())
        async for item in handle:
            yield item
        yield handle

    ctx = _ctx()
    events = await _collect(RagbitsFunctionAdapter(fn=fn), ctx)

    assert [e.type for e in events] == [
        EventType.RUN_STARTED,
        EventType.TEXT_MESSAGE_START,
        EventType.TEXT_MESSAGE_CONTENT,
        EventType.TEXT_MESSAGE_CONTENT,
        EventType.TEXT_MESSAGE_END,
        EventType.CUSTOM,  # ragbits.usage
        EventType.RUN_FINISHED,
    ]
    assert json.loads(memory_full(ctx)) == history
    assert ctx.memory_outcome.stamp.sdk == "ragbits"
    assert ctx.memory_outcome.stamp.version
    assert ctx.usage == {
        "input_tokens": 10,
        "output_tokens": 5,
        "total_tokens": 15,
        "requests": 1,
        "estimated_cost": 0.002,
        "tool_calls": 0,
    }
    assert ctx.provider == "openai"
    assert ctx.model == "gpt-4o-mini"


async def test_function_shape_leaves_the_journal_cut_to_the_serve_layer():
    """Consumer code may edit the history it was handed, so only the serve layer can cut a delta."""

    async def fn(user_input, agui_history, agent_history, user_context, settings):
        handle = _handle(["ok"], [{"role": "assistant", "content": "ok"}], _usage())
        async for item in handle:
            yield item
        yield handle

    ctx = _ctx()
    await _collect(RagbitsFunctionAdapter(fn=fn), ctx)

    # the function shape leaves the cut to the serve layer — that is exactly what AppCut means
    assert isinstance(ctx.memory_outcome, AppCut)


async def test_function_receives_the_stored_history_as_chatformat():
    prior = [{"role": "user", "content": "earlier"}]
    seen: dict = {}

    async def fn(user_input, agui_history, agent_history, user_context, settings):
        seen["input"] = user_input
        seen["history"] = agent_history
        handle = _handle([], prior, _usage())
        async for item in handle:
            yield item
        yield handle

    await _collect(RagbitsFunctionAdapter(fn=fn), _ctx(memory=json.dumps(prior).encode()))

    assert seen["history"] == prior
    assert seen["input"] == "hi"


async def test_a_multi_run_turn_accumulates_usage_and_takes_the_last_runs_memory():
    """A function may run several agents in sequence, yielding a handle per run (ADR 0008)."""
    first = [{"role": "assistant", "content": "draft"}]
    final = [{"role": "assistant", "content": "FINAL"}]

    async def fn(user_input, agui_history, agent_history, user_context, settings):
        for history, model in ((first, "a"), (final, "b")):
            handle = _handle(["x"], history, _usage(model=model, prompt=10, completion=5, cost=0.01))
            async for item in handle:
                yield item
            yield handle

    ctx = _ctx()
    await _collect(RagbitsFunctionAdapter(fn=fn), ctx)

    assert [call["model"] for call in ctx.llm_calls] == ["a", "b"]
    assert ctx.usage["requests"] == 2
    assert ctx.usage["total_tokens"] == 30
    assert ctx.usage["estimated_cost"] == 0.02
    # last-wins: the conversation continues from the final run's history
    assert json.loads(memory_full(ctx)) == final
    assert ctx.model == "b"


async def test_function_that_never_yields_its_handle_loses_memory_loudly(caplog):
    """Without the handle there is nothing to harvest — the conversation would silently forget."""

    async def fn(user_input, agui_history, agent_history, user_context, settings):
        handle = _handle(["hi"], [{"role": "assistant", "content": "hi"}], _usage())
        async for item in handle:
            yield item

    ctx = _ctx()
    with caplog.at_level("WARNING", logger="serve"):
        await _collect(RagbitsFunctionAdapter(fn=fn), ctx)

    assert memory_full(ctx) is None
    assert ctx.llm_calls == []
    assert "without yielding its AgentResultStreaming handle" in caplog.text


# --- the class shape -----------------------------------------------------------------------------


async def test_class_adapter_injects_stored_history_and_forces_keep_history():
    """``keep_history`` is the only way v1 threads history into a Prompt-class prompt."""
    prior = [{"role": "user", "content": "earlier"}]
    agent = _StubAgent(_handle(["ok"], prior + [{"role": "assistant", "content": "ok"}], _usage()))

    await _collect(RagbitsAgentAdapter(agent_factory=lambda: agent), _ctx(memory=json.dumps(prior).encode()))

    assert agent.seen_history == prior
    assert agent.keep_history is True
    assert agent.seen_input == "hi"


async def test_class_adapter_journals_only_the_turns_delta():
    prior = [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "sure"}]
    new = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
    agent = _StubAgent(_handle(["hello"], prior + new, _usage()))

    ctx = _ctx(memory=json.dumps(prior).encode())
    await _collect(RagbitsAgentAdapter(agent_factory=lambda: agent), ctx)

    assert isinstance(ctx.memory_outcome, AdapterCut)
    assert [json.loads(entry) for entry in ctx.memory_outcome.entries] == [new]


async def test_changing_the_agents_prompt_does_not_disturb_stored_memory():
    """The agent's instructions are not conversation, so editing them between deploys is invisible
    to the journal — the delta stays a plain append."""
    prior = [{"role": "user", "content": "earlier"}]
    run_history = [
        {"role": "system", "content": "a NEW system prompt"},
        {"role": "user", "content": "earlier"},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "ok"},
    ]
    agent = _StubAgent(_handle(["ok"], run_history, _usage()))

    ctx = _ctx(memory=json.dumps(prior).encode())
    await _collect(RagbitsAgentAdapter(agent_factory=lambda: agent), ctx)

    assert isinstance(ctx.memory_outcome, AdapterCut)
    assert [json.loads(entry) for entry in ctx.memory_outcome.entries] == [
        [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "ok"}]
    ]


async def test_a_conversation_stored_before_the_instructions_rule_self_heals():
    """Memory written by an earlier build still carries the agent's system prompt. The first turn
    after the change diverges the prefix, writes one checkpoint, and is clean from then on — so no
    migration is needed."""
    legacy = [{"role": "system", "content": "old prompt"}, {"role": "user", "content": "earlier"}]
    run_history = [
        {"role": "system", "content": "old prompt"},
        {"role": "user", "content": "earlier"},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "ok"},
    ]
    agent = _StubAgent(_handle(["ok"], run_history, _usage()))

    ctx = _ctx(memory=json.dumps(legacy).encode())
    await _collect(RagbitsAgentAdapter(agent_factory=lambda: agent), ctx)

    # the agent still saw the earlier exchange — only the instructions were dropped
    assert agent.seen_history == [{"role": "user", "content": "earlier"}]
    assert isinstance(ctx.memory_outcome, Rewritten)
    assert json.loads(ctx.memory_outcome.full) == run_history[1:]


async def test_a_run_that_produced_no_history_keeps_the_conversations_prior_memory():
    """Losing the reply is bad; overwriting a good history with an empty one is worse."""
    prior = [{"role": "user", "content": "earlier"}]
    agent = _StubAgent(_handle(["partial"], None, _usage()))

    ctx = _ctx(memory=json.dumps(prior).encode())
    await _collect(RagbitsAgentAdapter(agent_factory=lambda: agent), ctx)

    # nothing ran that produced a history: the adapter sets no outcome at all, and the canonical
    # reader (what the app itself uses) resolves that to NOTHING_RAN
    assert memory_outcome_of(ctx) == NoMemory(reason=NoMemoryReason.NOTHING_RAN)
    # the run still cost money, and that is still recorded
    assert len(ctx.llm_calls) == 1


async def test_usage_event_carries_v1s_own_per_model_cost():
    """v1 reports cost per request; core can only attribute a turn-level cost to a single model."""
    agent = _StubAgent(
        _handle(
            [ToolCall(id="c1", type="function", name="t", arguments="{}")],
            [{"role": "assistant", "content": "ok"}],
            Usage(
                requests=[
                    UsageItem(model="a", prompt_tokens=10, completion_tokens=1, total_tokens=11, estimated_cost=0.5),
                    UsageItem(model="b", prompt_tokens=20, completion_tokens=2, total_tokens=22, estimated_cost=0.25),
                ]
            ),
        )
    )

    ctx = _ctx()
    events = await _collect(RagbitsAgentAdapter(agent_factory=lambda: agent), ctx)

    usage_event = next(e for e in events if e.type == EventType.CUSTOM and e.name == "ragbits.usage")
    assert usage_event.value["usage"]["a"]["estimated_cost"] == 0.5
    assert usage_event.value["usage"]["b"]["estimated_cost"] == 0.25
    assert usage_event.value["usage"]["a"]["prompt_tokens"] == 10
    assert ctx.usage["tool_calls"] == 1


def test_llm_calls_carry_v1s_reported_cost_as_a_column():
    from rb2.adapters.ragbits.usage import llm_calls

    usage = Usage(
        requests=[
            UsageItem(
                model="litellm:openai/m", prompt_tokens=10, completion_tokens=1, total_tokens=11, estimated_cost=0.5
            )
        ]
    )

    assert llm_calls(usage)[0]["reported_cost_usd"] == 0.5
    assert llm_calls(None) == []


# --- model / provider normalisation --------------------------------------------------------------
#
# v1 never reports a bare model name: every ``LLM.get_model_id()`` is backend-tagged
# (``litellm:`` / ``mock:`` / ``local:``). These use that real shape — the fixtures above use bare
# ids, which is exactly why a tagged id reached the turns table unnoticed.


def test_the_backend_tag_is_split_off_the_model_name():
    from rb2.adapters.ragbits.usage import model_of

    assert model_of("litellm:gpt-4o-mini") == "gpt-4o-mini"
    # the provider prefix is the provider's, not the model's: it goes to provider_of
    assert model_of("litellm:openai/gpt-4o-mini") == "gpt-4o-mini"
    assert model_of("litellm:openrouter/openai/gpt-4o") == "openai/gpt-4o"
    assert model_of("local:meta-llama/Llama-3") == "Llama-3"
    assert model_of("mock:whatever") == "whatever"
    # an untagged id is read the same way, and a colon inside a real model name is NOT a backend tag
    assert model_of("gpt-4o-mini") == "gpt-4o-mini"
    assert model_of("ollama_chat/llama3:8b") == "llama3:8b"


def test_the_provider_is_read_after_the_tag_comes_off():
    from rb2.adapters.ragbits.usage import provider_of

    # the bug: splitting the tagged id on "/" yielded "litellm:openai", which prices nothing
    assert provider_of("litellm:openai/gpt-4o-mini") == "openai"
    assert provider_of("litellm:anthropic/claude-sonnet-4-5") == "anthropic"
    assert provider_of("litellm:openrouter/openai/gpt-4o") == "openrouter"
    # a bare LiteLLM id carries no provider — None, never a guess
    assert provider_of("litellm:gpt-4o-mini") is None


async def test_a_turn_records_the_model_name_not_v1s_backend_tag():
    """``resolve_price`` matches an exact (provider, model), so a stored ``litellm:`` prefix
    silently matches no price and every cost aggregate groups on the wrong key."""
    agent = _StubAgent(_handle(["ok"], [{"role": "assistant", "content": "ok"}], _usage(model="litellm:gpt-4o-mini")))

    ctx = _ctx()
    events = await _collect(RagbitsAgentAdapter(agent_factory=lambda: agent), ctx)

    assert ctx.model == "gpt-4o-mini"
    assert ctx.provider is None
    # nothing is lost: v1's exact id stays on the row
    assert ctx.llm_calls[-1]["raw"]["model_id"] == "litellm:gpt-4o-mini"
    # and the UI event is keyed the same way
    usage_event = next(e for e in events if e.type == EventType.CUSTOM and e.name == "ragbits.usage")
    assert set(usage_event.value["usage"]) == {"gpt-4o-mini"}


async def test_a_provider_qualified_tagged_id_yields_its_provider():
    agent = _StubAgent(
        _handle(["ok"], [{"role": "assistant", "content": "ok"}], _usage(model="litellm:openai/gpt-4o-mini"))
    )

    ctx = _ctx()
    await _collect(RagbitsAgentAdapter(agent_factory=lambda: agent), ctx)

    assert ctx.provider == "openai"
    assert ctx.model == "gpt-4o-mini"


async def test_a_run_that_dies_mid_stream_still_bills_its_partial_spend():
    """A failed turn's completed model calls were really paid for. `llm_calls` is the one usage
    channel the serve layer still writes on an error turn, so the dead run's usage is harvested
    before the re-raise — the same rule the compaction path applies to its own partial spend."""
    import pytest

    async def generator():
        yield "part of an ans"
        yield _usage(model="litellm:openai/gpt-4o-mini", cost=0.004)
        raise RuntimeError("provider dropped the stream")

    class _DyingAgent(_StubAgent):
        def __init__(self):
            super().__init__(AgentResultStreaming(generator()))

    ctx = _ctx()
    with pytest.raises(RuntimeError):
        await _collect(RagbitsAgentAdapter(agent_factory=_DyingAgent, autocompact=False), ctx)

    assert len(ctx.llm_calls) == 1
    assert ctx.llm_calls[0]["model"] == "gpt-4o-mini"
    assert ctx.llm_calls[0]["raw"]["estimated_cost"] == 0.004
    assert ctx.usage["input_tokens"] == 10
    assert ctx.usage["output_tokens"] == 5


async def test_an_empty_run_input_hands_the_agent_an_empty_string_not_none():
    """`None` reaching a `str`-prompt agent makes v1 substitute the *system prompt* as the user
    message; the function and chat paths already normalise to `""` and the class path must agree."""
    agent = _StubAgent(_handle(["ok"], [{"role": "assistant", "content": "ok"}], _usage()))
    run_input = RunAgentInput(
        thread_id="t1", run_id="r1", messages=[], tools=[], context=[], state=None, forwarded_props=None
    )
    ctx = TurnContext(tenant_id="t", conversation_id="c1", run_input=run_input)

    await _collect(RagbitsAgentAdapter(agent_factory=lambda: agent), ctx)

    assert agent.seen_input == ""
