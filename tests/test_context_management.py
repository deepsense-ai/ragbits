"""Context management for pydantic-ai agents (ADR 0157): budget, spill, compaction, prepared summaries.

Pure tests: the cache is a dict, the models are ``FunctionModel``s.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any, SupportsFloat

import pytest
from ag_ui.core import RunAgentInput
from pydantic_ai import Agent, CapabilityEvent, ModelMessagesTypeAdapter
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage
from rb2.core.adapter import ContextWindowExceededError, TurnContext
from rb2.core.events import COMPACTION_EVENT, CONTEXT_USAGE_EVENT
from rb2.adapters.pydantic.adapter import PydanticFunctionAdapter
from rb2.adapters.pydantic.context import (
    MANUAL,
    CacheOverflowStore,
    ContextBudget,
    ContextManagement,
    ContextSettings,
    ConversationCompacted,
    PreparedSummary,
    context_agui_event,
    conversation_key,
    is_summary_part,
    message_mark,
    summary_of,
)
from rb2.adapters.pydantic.context.summary import SummaryStore, current_turn_start

START = datetime(2026, 1, 1, tzinfo=timezone.utc)


class DictCache:
    """``TtlCache`` in a dict; time limits are not enforced."""

    def __init__(self) -> None:
        self.entries: dict[tuple[str | None, str], dict[str, Any]] = {}

    async def get(self, key: str, *, collection: str | None = None) -> dict[str, Any] | None:
        return self.entries.get((collection, key))

    async def put(
        self, key: str, value: Mapping[str, Any], *, collection: str | None = None, ttl: SupportsFloat | None = None
    ) -> None:
        self.entries[(collection, key)] = dict(value)

    async def delete(self, key: str, *, collection: str | None = None) -> bool:
        return self.entries.pop((collection, key), None) is not None


def _history(turns: int, *, text_chars: int = 40, input_tokens: int = 0) -> list[ModelMessage]:
    """``turns`` question/answer turns; the last answer reports ``input_tokens`` used."""
    messages: list[ModelMessage] = []
    for i in range(turns):
        at = START + timedelta(minutes=i)
        messages.append(ModelRequest(parts=[UserPromptPart(content=f"question {i}", timestamp=at)], timestamp=at))
        messages.append(ModelResponse(parts=[TextPart(content=f"answer {i} " + "x" * text_chars)], timestamp=at))
    if input_tokens:
        last = messages[-1]
        assert isinstance(last, ModelResponse)
        messages[-1] = replace(last, usage=RequestUsage(input_tokens=input_tokens))
    return messages


def _user_prompts(messages: list[ModelMessage]) -> list[str]:
    return [
        str(part.content)
        for message in messages
        if isinstance(message, ModelRequest)
        for part in message.parts
        if isinstance(part, UserPromptPart)
    ]


def _summarizer(calls: list[str]) -> FunctionModel:
    def summarize(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        prompt = messages[-1].parts[-1]
        assert isinstance(prompt, UserPromptPart)
        calls.append(str(prompt.content))
        return ModelResponse(parts=[TextPart(content=f"SUMMARY#{len(calls)}")])

    return FunctionModel(summarize)


def _turn(tenant_id: str = "t") -> TurnContext:
    run_input = RunAgentInput(
        thread_id="c1", run_id="r1", messages=[], tools=[], context=[], state=None, forwarded_props=None
    )
    return TurnContext(tenant_id=tenant_id, conversation_id="c1", run_input=run_input)


def _manager(calls: list[str], cache: DictCache | None = None, **settings: Any) -> ContextManagement:
    return ContextManagement(
        cache=cache or DictCache(), summarizer=_summarizer(calls), settings=ContextSettings(**settings)
    )


@pytest.mark.parametrize(
    ("window", "expected"),
    [(1_050_000, 200_000), (128_000, 115_200)],
)
def test_budget_is_the_smaller_of_ninety_percent_of_the_window_and_the_cap(window: int, expected: int) -> None:
    budget = ContextBudget(window_tokens=window)

    assert budget.tokens == expected
    assert budget.target_tokens == int(expected * 0.4)
    assert budget.prepare_tokens == int(expected * 0.6)


def test_settings_refuse_a_target_above_the_prepare_point() -> None:
    with pytest.raises(ValueError):
        ContextSettings(target_fraction=0.7, prepare_fraction=0.6)


async def test_the_harness_summary_is_found_by_its_prefix() -> None:
    calls: list[str] = []
    manager = _manager(calls)

    compacted, _ = await manager.compact_with(manager.summarizing_all(), _history(4))

    assert any(is_summary_part(part) for message in compacted for part in message.parts)
    assert summary_of(compacted) == "SUMMARY#1"


async def test_spilled_output_reads_back_only_in_its_conversation() -> None:
    cache = DictCache()
    store = CacheOverflowStore(cache=cache, scope="c1", ttl_seconds=60)
    other = CacheOverflowStore(cache=cache, scope="c2", ttl_seconds=60)

    handle = await store.write("run/call.0.json", b"\x00big output")

    assert await store.read(handle) == b"\x00big output"
    with pytest.raises(FileNotFoundError):
        await other.read(handle)


def test_current_turn_starts_at_the_tool_call_when_the_question_rides_a_tool_result() -> None:
    history = _history(2)
    call = ModelResponse(parts=[ToolCallPart(tool_name="t", args="{}", tool_call_id="c")])
    merged = ModelRequest(
        parts=[ToolReturnPart(tool_name="t", content="out", tool_call_id="c"), UserPromptPart(content="next")]
    )

    assert current_turn_start(history) == 2
    assert current_turn_start([*history, call, merged]) == len(history)


def test_prepared_summary_still_applies_after_redaction_rewrote_the_text() -> None:
    history = _history(6)
    compacted = [ModelRequest(parts=[]), *history[8:]]
    prepared = PreparedSummary.between(history, compacted)
    assert prepared is not None
    redacted = [
        replace(message, parts=[replace(part, content="[PERSON]") for part in message.parts]) for message in history
    ]

    assert prepared.covered == 8
    assert message_mark(redacted[7]) == prepared.mark
    assert prepared.apply([*redacted, ModelRequest(parts=[UserPromptPart("new")])])[0] == compacted[0]


def test_prepared_summary_does_not_apply_to_another_history() -> None:
    history = _history(6)
    prepared = PreparedSummary.between(history, [ModelRequest(parts=[]), *history[8:]])
    assert prepared is not None

    assert not prepared.applies_to(_history(3))


async def test_background_summary_waits_for_the_prepare_point() -> None:
    calls: list[str] = []
    manager = _manager(calls, keep_tokens=10)
    budget = manager.budget(100_000)

    manager.prepare_in_background("t", "c1", _history(10, input_tokens=budget.prepare_tokens - 1), budget)
    await manager.wait_for_background()

    assert calls == []


async def test_reaching_the_budget_swaps_in_the_prepared_summary_without_a_model_call() -> None:
    calls: list[str] = []
    manager = _manager(calls, keep_tokens=10)
    budget = manager.budget(100_000)
    history = _history(30, text_chars=8_000)
    manager.prepare_in_background("t", "c1", history, budget)
    await manager.wait_for_background()
    assert len(calls) == 1
    turn = _turn()
    context = await manager.turn(turn, budget)
    long_question = ModelRequest(parts=[UserPromptPart("p" * 124_000)])

    compaction = await context.compact([*history, long_question])

    assert len(calls) == 1
    assert compaction.prepared
    assert compaction.summary == "SUMMARY#1"
    assert compaction.after_tokens <= budget.target_tokens
    assert [call["agent_id"] for call in turn.llm_calls] == ["compaction"]


async def test_without_a_prepared_summary_compaction_summarizes_in_the_turn() -> None:
    calls: list[str] = []
    manager = _manager(calls, keep_tokens=10)
    budget = manager.budget(100_000)
    turn = _turn()
    context = await manager.turn(turn, budget)
    history = _history(10, text_chars=200, input_tokens=budget.tokens + 1)

    compaction = await context.compact([*history, ModelRequest(parts=[UserPromptPart("q")])])

    assert not compaction.prepared
    assert compaction.summary == "SUMMARY#1"
    assert compaction.after_tokens < compaction.before_tokens
    assert len(turn.llm_calls) == 1


async def test_an_automatic_compaction_leaves_the_next_turns_reading_alone() -> None:
    manager = _manager([], keep_tokens=10)
    budget = manager.budget(100_000)
    context = await manager.turn(_turn(), budget)
    history = _history(10, text_chars=200, input_tokens=budget.tokens + 1)

    compaction = await context.compact([*history, ModelRequest(parts=[UserPromptPart("q")])])

    next_turn = await manager.turn(_turn(), budget)
    untouched = await _manager([]).turn(_turn(), budget)
    assert next_turn.measure(compaction.messages) == untouched.measure(compaction.messages)


async def test_manual_compact_with_a_focus_puts_the_focus_in_the_prompt() -> None:
    calls: list[str] = []
    manager = _manager(calls)
    context = await manager.turn(_turn(), manager.budget(100_000))

    compaction = await context.compact(_history(4), reason=MANUAL, focus="the Notion pages")

    assert "the Notion pages" in calls[0]
    assert summary_of(compaction.messages) == "SUMMARY#1"


async def test_manual_compact_puts_every_turn_in_the_summary() -> None:
    calls: list[str] = []
    manager = _manager(calls)
    context = await manager.turn(_turn(), manager.budget(100_000))
    history = _history(2, text_chars=2_000, input_tokens=5_000)

    compaction = await context.compact(history, reason=MANUAL)
    again = await context.compact(compaction.messages, reason=MANUAL)

    next_turn = await manager.turn(_turn(), manager.budget(100_000))
    assert _user_prompts(compaction.messages) == []
    assert compaction.after_tokens < compaction.before_tokens
    assert again.before_tokens == compaction.after_tokens
    assert next_turn.measure(again.messages) == again.after_tokens


async def test_manual_compact_without_a_focus_starts_from_the_prepared_summary() -> None:
    calls: list[str] = []
    manager = _manager(calls, keep_tokens=10)
    budget = manager.budget(100_000)
    history = _history(10, text_chars=200, input_tokens=budget.prepare_tokens)
    manager.prepare_in_background("t", "c1", history, budget)
    await manager.wait_for_background()
    context = await manager.turn(_turn(), budget)

    compaction = await context.compact(history, reason=MANUAL)

    next_turn = await manager.turn(_turn(), budget)
    assert compaction.prepared
    assert len(calls) == 2
    assert "SUMMARY#1" in calls[1]
    assert _user_prompts(compaction.messages) == []
    assert next_turn.measure(compaction.messages) == compaction.after_tokens


async def test_background_summarizer_spend_is_billed_to_the_next_turn() -> None:
    calls: list[str] = []
    manager = _manager(calls, keep_tokens=10)
    budget = manager.budget(100_000)
    manager.prepare_in_background("t", "c1", _history(10, text_chars=200, input_tokens=budget.prepare_tokens), budget)
    await manager.wait_for_background()
    first, second = _turn(), _turn()

    await manager.turn(first, budget)
    await manager.turn(second, budget)

    assert [call["agent_id"] for call in first.llm_calls] == ["compaction"]
    assert second.llm_calls == []


def _answering_agent(seen: list[list[ModelMessage]]) -> Agent[None, str]:
    def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(messages)
        return ModelResponse(parts=[TextPart(content="done")])

    async def stream_answer(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str]:
        seen.append(messages)
        yield "done"

    return Agent(FunctionModel(answer, stream_function=stream_answer))


async def test_a_run_over_budget_compacts_once_and_shows_the_compaction() -> None:
    calls: list[str] = []
    seen: list[list[ModelMessage]] = []
    manager = _manager(calls, keep_tokens=10)
    budget = manager.budget(100_000)
    context = await manager.turn(_turn(), budget)
    history = _history(10, text_chars=200, input_tokens=budget.tokens + 1)

    async with _answering_agent(seen).run_stream_events(
        "and now?", message_history=history, capabilities=context.capabilities()
    ) as stream:
        events = [event async for event in stream]

    custom = [context_agui_event(event) for event in events if isinstance(event, CapabilityEvent)]
    shown = [(event.name, event.value.get("phase")) for event in custom if event is not None]
    assert shown == [(COMPACTION_EVENT, "started"), (COMPACTION_EVENT, "done")]
    assert summary_of(seen[0]) == "SUMMARY#1"
    assert len(calls) == 1


async def test_a_history_still_over_budget_after_compaction_ends_the_turn() -> None:
    manager = _manager([], keep_tokens=10)
    budget = manager.budget(100_000)
    context = await manager.turn(_turn(), budget)
    huge_question = ModelRequest(parts=[UserPromptPart("y" * budget.tokens * 5)])

    with pytest.raises(ContextWindowExceededError):
        await _answering_agent([]).run(
            message_history=[*_history(2), huge_question], capabilities=context.capabilities()
        )


async def test_large_tool_output_spills_and_reads_back() -> None:
    cache = DictCache()
    manager = _manager([], cache=cache, spill_over_chars=100, spill_preview_chars=20)
    context = await manager.turn(_turn(), manager.budget(100_000))
    big = "line\n" * 1_000
    replies: list[str] = []

    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        last = messages[-1].parts[-1]
        if isinstance(last, UserPromptPart):
            return ModelResponse(parts=[ToolCallPart(tool_name="fetch", args="{}", tool_call_id="c1")])
        assert isinstance(last, ToolReturnPart)
        replies.append(str(last.content))
        return ModelResponse(parts=[TextPart(content="ok")])

    agent = Agent(FunctionModel(model))

    @agent.tool_plain
    def fetch() -> str:
        return big

    result = await agent.run("go", capabilities=context.capabilities())
    tool_return = next(
        part for message in result.all_messages() for part in message.parts if isinstance(part, ToolReturnPart)
    )
    handle = tool_return.metadata["overflow_handle"]

    assert "read_tool_result" in replies[0]
    assert len(replies[0]) < len(big)
    scope = conversation_key("t", "c1")
    assert await CacheOverflowStore(cache=cache, scope=scope, ttl_seconds=1).read(handle) == big.encode()
    with pytest.raises(FileNotFoundError):
        await CacheOverflowStore(cache=cache, scope=conversation_key("u", "c1"), ttl_seconds=1).read(handle)


def test_stored_summary_round_trips_through_json() -> None:
    history = _history(4)
    prepared = PreparedSummary.between(history, [ModelRequest(parts=[]), *history[6:]])
    assert prepared is not None

    restored = PreparedSummary.from_cache(prepared.to_cache())

    assert restored == prepared
    assert ModelMessagesTypeAdapter.dump_json(restored.replacement) == ModelMessagesTypeAdapter.dump_json(
        prepared.replacement
    )


async def test_the_function_adapter_forwards_compactions_but_not_request_sizes() -> None:
    manager = _manager([], keep_tokens=10)
    turn = _turn()
    budget = manager.budget(100_000)
    context = await manager.turn(turn, budget)
    agent = _answering_agent([])
    history = _history(10, text_chars=200, input_tokens=budget.tokens + 1)

    async def fn(**_: Any) -> AsyncIterator[Any]:
        async with agent.run_stream_events(
            "hi", message_history=history, capabilities=context.capabilities()
        ) as stream:
            async for event in stream:
                yield event

    events = [event async for event in PydanticFunctionAdapter(fn=fn).stream(turn)]

    names = [getattr(event, "name", None) for event in events]
    assert COMPACTION_EVENT in names
    assert CONTEXT_USAGE_EVENT not in names


async def test_a_run_after_a_compaction_between_runs_does_not_compact_again() -> None:
    calls: list[str] = []
    manager = _manager(calls, keep_tokens=10)
    budget = manager.budget(100_000)
    context = await manager.turn(_turn(), budget)
    history = _history(10, text_chars=40_000, input_tokens=budget.tokens + 1)
    compaction = await context.compact(history)

    async with _answering_agent([]).run_stream_events(
        "and now?", message_history=compaction.messages, capabilities=context.capabilities()
    ) as stream:
        events = [event async for event in stream]

    assert compaction.changed
    assert not any(isinstance(event, ConversationCompacted) for event in events)


async def test_instructions_dropped_from_stored_memory_are_not_counted_twice() -> None:
    manager = _manager([])
    context = await manager.turn(_turn(), manager.budget(100_000))
    stored = _history(2, input_tokens=5_000)
    request = ModelRequest(parts=[UserPromptPart("next")], instructions="i" * 4_000)

    assert context.measure([*stored, request]) == context.measure(
        [*stored, ModelRequest(parts=[UserPromptPart("next")])]
    )


async def test_a_prepared_summary_and_its_spend_stay_in_their_tenant() -> None:
    calls: list[str] = []
    manager = _manager(calls, keep_tokens=10)
    budget = manager.budget(100_000)
    history = _history(10, text_chars=200, input_tokens=budget.prepare_tokens)
    manager.prepare_in_background("t", "c1", history, budget)
    await manager.wait_for_background()
    other = _turn(tenant_id="u")

    context = await manager.turn(other, budget)

    assert context.prepared is None
    assert other.llm_calls == []


async def test_a_compaction_that_changes_nothing_reports_no_summary() -> None:
    manager = _manager([])
    context = await manager.turn(_turn(), manager.budget(100_000))
    history = _history(2)

    compaction = await context.compact(list(history))

    assert not compaction.changed
    assert compaction.summary is None


class YieldingCache(DictCache):
    """``DictCache`` that yields to the loop on every call, as a networked cache does."""

    async def get(self, key: str, *, collection: str | None = None) -> dict[str, Any] | None:
        await asyncio.sleep(0)
        return await super().get(key, collection=collection)

    async def put(
        self, key: str, value: Mapping[str, Any], *, collection: str | None = None, ttl: SupportsFloat | None = None
    ) -> None:
        await asyncio.sleep(0)
        await super().put(key, value, collection=collection, ttl=ttl)

    async def delete(self, key: str, *, collection: str | None = None) -> bool:
        await asyncio.sleep(0)
        return await super().delete(key, collection=collection)


async def test_spend_added_while_a_turn_bills_it_is_not_lost() -> None:
    store = SummaryStore(cache=YieldingCache(), ttl_seconds=60)
    await store.add_spend("k", [{"n": 1}])

    taken, _ = await asyncio.gather(store.take_spend("k"), store.add_spend("k", [{"n": 2}]))

    assert [*taken, *await store.take_spend("k")] == [{"n": 1}, {"n": 2}]


async def test_the_next_turn_measures_what_memory_kept_not_what_the_run_held() -> None:
    manager = _manager([])
    budget = manager.budget(100_000)
    run = _history(2, text_chars=8_000, input_tokens=3_000)
    stored = [replace(m, parts=[replace(p, content="kept") for p in m.parts]) for m in run]
    context = await manager.turn(_turn(), budget)

    gauge = await context.remember_stored(run, stored)
    next_turn = await manager.turn(_turn(), budget)

    assert gauge.value["used_tokens"] < 3_000 - 3_000 // 2
    assert next_turn.measure(stored) == gauge.value["used_tokens"]
