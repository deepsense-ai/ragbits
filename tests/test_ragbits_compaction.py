"""Context-window rescue for the ragbits adapters (ADR 0015).

The promise ADR 0015 makes is not "compaction happens" — it is that a conversation which
outgrows the model does not dead-end. So these check both halves: the history really gets shorter,
and the *next* turn can therefore run. Detection is checked as tightly as the rescue, because a
false positive silently rewrites a user's history over an unrelated 400.
"""

from __future__ import annotations

import json

import pytest
from ag_ui.core import EventType, RunAgentInput
from ag_ui.core.types import UserMessage as AguiUserMessage
from memory_helpers import memory_full
from ragbits.agents.exceptions import AgentMaxTokensExceededError
from ragbits.core.llms.base import Usage, UsageItem
from rb2.adapters.ragbits import RagbitsAgentAdapter, RagbitsFunctionAdapter
from rb2.adapters.ragbits.compaction import (
    _SUMMARY_HEADER,
    CompactionFailed,
    compact_history,
    compaction_calls,
    is_context_limit_error,
    trim_history,
)
from rb2.core.adapter import ContextWindowExceededError, Rewritten, TurnContext

from .test_ragbits_real_agent import FakeLLM
from .test_serve_ragbits_adapter import _handle, _StubAgent, _usage


def _long_history(turns: int = 20) -> list[dict]:
    history: list[dict] = [{"role": "system", "content": "be brief"}]
    for i in range(turns):
        history.append({"role": "user", "content": f"question {i}"})
        history.append({"role": "assistant", "content": f"answer {i}"})
    return history


# --- detection --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "message",
    [
        "context_length_exceeded",
        "This model's maximum context length is 8192 tokens",
        "prompt is too long: 250000 tokens",
        # Verified against real provider text (2026-09-03) — see ADR 0065.
        "Input is too long for requested model",
        "input length and `max_tokens` exceed context limit",
        "The input token count (461428) exceeds the maximum number of tokens allowed (131072).",
    ],
)
def test_provider_overflow_messages_are_recognised(message):
    assert is_context_limit_error(RuntimeError(message))


def test_v1s_own_token_budget_counts_as_overflow():
    """An app that set ``max_prompt_tokens`` is describing the same condition the provider would
    report a few tokens later, and the rescue is identical."""
    assert is_context_limit_error(AgentMaxTokensExceededError("prompt", 100, 200))


@pytest.mark.parametrize(
    "message",
    ["invalid api key", "rate limit exceeded", "the tool raised a ValueError", "bad request"],
)
def test_unrelated_failures_do_not_trigger_a_rewrite(message):
    """A false positive here silently rewrites the user's stored conversation."""
    assert not is_context_limit_error(RuntimeError(message))


# --- summarizing ------------------------------------------------------------------------------


async def test_compaction_shortens_the_history_and_keeps_the_recent_tail():
    history = _long_history()
    llm = FakeLLM([])

    compacted, usage = await compact_history(history, llm, keep_tail=6, chunk_size=10)

    assert len(compacted) < len(history)
    # the system message survives verbatim: it is the agent's instructions, not conversation
    assert compacted[0] == {"role": "system", "content": "be brief"}
    assert compacted[1]["content"].startswith(_SUMMARY_HEADER)
    # the newest exchange is still there, word for word
    assert compacted[-1] == history[-1]
    assert usage.n_requests == len(llm.seen_prompts) > 0


async def test_the_old_portion_is_summarized_in_windows():
    """The failing turn just proved the whole history does NOT fit in one request, so a single-shot
    "summarize all of this" call would die on the same limit."""
    llm = FakeLLM([])

    await compact_history(_long_history(30), llm, keep_tail=4, chunk_size=8)

    assert len(llm.seen_prompts) > 1


async def test_the_tail_starts_at_a_user_message():
    """Starting mid-exchange would orphan an assistant reply from the question it answers."""
    compacted, _ = await compact_history(_long_history(), FakeLLM([]), keep_tail=5)

    tail_start = next(
        i for i, m in enumerate(compacted) if m["content"] == "Understood — continuing from that summary."
    )
    assert compacted[tail_start + 1]["role"] == "user"


async def test_a_short_history_is_returned_untouched():
    history = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
    llm = FakeLLM([])

    compacted, usage = await compact_history(history, llm)

    assert compacted == history
    assert len(llm.seen_prompts) == 0
    assert usage.n_requests == 0


async def test_multimodal_messages_are_summarized_as_attachments_not_bytes():
    history = [
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]},
        *_long_history(10)[1:],
    ]

    await compact_history(history, llm := FakeLLM([]), keep_tail=4, chunk_size=50)

    assert len(llm.seen_prompts) > 0  # it did not choke on the list content


def test_the_summarizers_spend_is_attributable():
    """Compaction fires when a turn is about to fail, and llm_calls is the only usage channel the
    serve layer still writes on an error turn."""
    calls = compaction_calls(
        Usage(
            requests=[UsageItem(model="m", prompt_tokens=10, completion_tokens=2, total_tokens=12, estimated_cost=0.5)]
        )
    )

    assert [(row["agent_id"], row["purpose"]) for row in calls] == [("compaction", "compaction")]


# --- trimming ---------------------------------------------------------------------------------


def test_trimming_keeps_the_system_message_and_the_tail():
    trimmed = trim_history(_long_history(), keep_tail=4)

    assert trimmed[0]["role"] == "system"
    assert trimmed[1]["content"].startswith(_SUMMARY_HEADER)
    assert trimmed[-1] == _long_history()[-1]
    assert len(trimmed) < len(_long_history())


def test_trimming_a_short_history_changes_nothing():
    history = [{"role": "user", "content": "hi"}]
    assert trim_history(history) == history


# --- the adapters -----------------------------------------------------------------------------


def _run_input() -> RunAgentInput:
    return RunAgentInput(
        thread_id="t1",
        run_id="r1",
        messages=[AguiUserMessage(id="u1", role="user", content="hi")],
        tools=[],
        context=[],
        state=None,
        forwarded_props=None,
    )


class _OverflowingAgent(_StubAgent):
    """Fails the first run with an overflow, succeeds on the retry — the rescue's happy path."""

    def __init__(self, handle) -> None:
        super().__init__(handle)
        self.runs = 0
        self.llm = FakeLLM([])

    def run_streaming(self, user_input=None, context=None):
        self.runs += 1
        if self.runs == 1:
            raise RuntimeError("context_length_exceeded")
        return super().run_streaming(user_input, context)


async def _collect(adapter, ctx) -> list:
    return [event async for event in adapter.stream(ctx)]


async def test_the_class_adapter_compacts_and_retries_once():
    prior = _long_history()
    final = [*prior, {"role": "assistant", "content": "ok"}]
    agent = _OverflowingAgent(_handle(["ok"], final, _usage()))

    ctx = TurnContext(tenant_id="t", conversation_id="c1", run_input=_run_input(), memory=json.dumps(prior).encode())
    events = await _collect(RagbitsAgentAdapter(agent_factory=lambda: agent), ctx)

    assert agent.runs == 2  # it really retried
    assert next(e for e in events if e.type == EventType.TEXT_MESSAGE_CONTENT).delta == "ok"
    # a rewritten history cannot be a delta against the old journal rows
    assert isinstance(ctx.memory_outcome, Rewritten)
    # the summarizer is billed even though the turn recovered
    assert any(call.get("agent_id") == call.get("purpose") == "compaction" for call in ctx.llm_calls)


async def test_an_unrelated_failure_is_not_retried():
    class _Boom(_StubAgent):
        def run_streaming(self, user_input=None, context=None):
            raise RuntimeError("invalid api key")

    ctx = TurnContext(tenant_id="t", conversation_id="c1", run_input=_run_input())

    with pytest.raises(RuntimeError, match="invalid api key"):
        await _collect(RagbitsAgentAdapter(agent_factory=lambda: _Boom(None)), ctx)


async def test_autocompact_off_lets_the_overflow_through():
    agent = _OverflowingAgent(_handle(["ok"], [], _usage()))
    ctx = TurnContext(tenant_id="t", conversation_id="c1", run_input=_run_input())

    with pytest.raises(RuntimeError, match="context_length_exceeded"):
        await _collect(RagbitsAgentAdapter(agent_factory=lambda: agent, autocompact=False), ctx)


async def test_the_function_shape_shortens_memory_and_fails_readably():
    """A consumer function cannot be re-run — its side effects already happened — so the rescue is
    memory-only: this turn fails, the next one fits."""
    prior = _long_history()

    async def fn(user_input, agui_history, agent_history, user_context, settings):
        raise RuntimeError("prompt is too long")
        yield  # pragma: no cover - makes fn an async generator

    ctx = TurnContext(tenant_id="t", conversation_id="c1", run_input=_run_input(), memory=json.dumps(prior).encode())
    with pytest.raises(ContextWindowExceededError):
        await _collect(RagbitsFunctionAdapter(fn=fn), ctx)

    shortened = json.loads(memory_full(ctx))
    assert len(shortened) < len(prior)
    assert ctx.memory_outcome.stamp.sdk == "ragbits"


# --- the overflow compaction cannot fix -----------------------------------------------------


def _unshortenable() -> list[dict]:
    """A history with nothing before the recent tail to fold: the overflow *is* the tail.

    One pasted document or one inline image data URI is exactly this shape — short enough that
    `_tail_start` walks back to 0, large enough that the provider still refuses it.
    """
    return [{"role": "user", "content": "X" * 100_000}, {"role": "assistant", "content": "ok"}]


async def test_the_class_adapter_does_not_retry_a_request_compaction_cannot_shrink():
    """Compaction returns the history untouched, so a retry would re-send a byte-identical request
    to the model that just refused it — a second guaranteed rejection, billed and awaited."""
    prior = _unshortenable()
    agent = _OverflowingAgent(_handle(["ok"], [], _usage()))

    ctx = TurnContext(tenant_id="t", conversation_id="c1", run_input=_run_input(), memory=json.dumps(prior).encode())
    with pytest.raises(ContextWindowExceededError, match="too large"):
        await _collect(RagbitsAgentAdapter(agent_factory=lambda: agent), ctx)

    assert agent.runs == 1  # it did NOT buy a second doomed run
    assert memory_full(ctx) is None  # and did not rewrite memory to itself


async def test_the_function_shape_leaves_memory_alone_when_it_cannot_shorten_it():
    """Storing the same history back would leave every later turn failing identically, with the
    rescue firing each time and nothing to show for it."""
    prior = _unshortenable()

    async def fn(user_input, agui_history, agent_history, user_context, settings):
        raise RuntimeError("prompt is too long")
        yield  # pragma: no cover - makes fn an async generator

    ctx = TurnContext(tenant_id="t", conversation_id="c1", run_input=_run_input(), memory=json.dumps(prior).encode())
    with pytest.raises(ContextWindowExceededError, match="too large"):
        await _collect(RagbitsFunctionAdapter(fn=fn), ctx)

    assert memory_full(ctx) is None


async def test_the_chat_shape_leaves_memory_alone_when_it_cannot_shorten_it():
    from ragbits.chat.interface import ChatInterface

    from .test_serve_ragbits_chat_adapter import _collect as _collect_chat

    class Overflowing(ChatInterface):
        async def chat(self, message, history, context):
            raise RuntimeError("context_length_exceeded")
            yield  # pragma: no cover - makes chat an async generator

    prior = _unshortenable()
    ctx = TurnContext(tenant_id="t", conversation_id="c1", run_input=_run_input(), memory=json.dumps(prior).encode())
    with pytest.raises(ContextWindowExceededError, match="too large"):
        await _collect_chat(Overflowing, ctx)

    assert memory_full(ctx) is None


async def test_the_function_shape_summarizes_when_given_an_llm():
    prior = _long_history()
    llm = FakeLLM([])

    async def fn(user_input, agui_history, agent_history, user_context, settings):
        raise RuntimeError("prompt is too long")
        yield  # pragma: no cover

    ctx = TurnContext(tenant_id="t", conversation_id="c1", run_input=_run_input(), memory=json.dumps(prior).encode())
    with pytest.raises(ContextWindowExceededError):
        await _collect(RagbitsFunctionAdapter(fn=fn, compaction_llm=llm), ctx)

    assert len(llm.seen_prompts) > 0
    assert any(call.get("agent_id") == call.get("purpose") == "compaction" for call in ctx.llm_calls)


# --- when the rescue itself fails ----------------------------------------------------------------
#
# Compaction runs from inside the `except` that caught the overflow, so an exception raised there
# replaces the original error — and the user is told about a rate limit instead of the one thing
# they can act on. A remedy that fails must not also destroy the diagnosis.


class _BrokenLLM(FakeLLM):
    """A summarizer that is down — the provider outage that lands exactly when a turn overflows."""

    def __init__(self) -> None:
        super().__init__([])

    async def _call_streaming(self, *args, **kwargs):
        raise RuntimeError("429 rate limit exceeded")
        yield  # pragma: no cover


async def test_a_failed_summarizer_still_reports_the_overflow(caplog):
    agent = _OverflowingAgent(_handle(["ok"], [], _usage()))
    agent.llm = _BrokenLLM()

    ctx = TurnContext(
        tenant_id="t", conversation_id="c1", run_input=_run_input(), memory=json.dumps(_long_history()).encode()
    )
    with pytest.raises(ContextWindowExceededError) as raised:
        await _collect(RagbitsAgentAdapter(agent_factory=lambda: agent), ctx)

    # the user hears about the context window, not about the summarizer's 429
    assert "context window" in str(raised.value)
    assert "429" not in str(raised.value)
    # ...and the original overflow is still the cause, so the traceback keeps the real story
    assert isinstance(raised.value.__cause__, RuntimeError)
    assert agent.runs == 1  # no pointless retry against a history that was never shortened


async def test_a_failed_summarizer_in_the_function_shape_reports_the_overflow():
    async def fn(user_input, agui_history, agent_history, user_context, settings):
        raise RuntimeError("prompt is too long")
        yield  # pragma: no cover

    ctx = TurnContext(
        tenant_id="t", conversation_id="c1", run_input=_run_input(), memory=json.dumps(_long_history()).encode()
    )
    with pytest.raises(ContextWindowExceededError) as raised:
        await _collect(RagbitsFunctionAdapter(fn=fn, compaction_llm=_BrokenLLM()), ctx)

    assert "context window" in str(raised.value)
    # nothing was compacted, so the stored history must not have been rewritten
    assert memory_full(ctx) is None


# --- the summarizer is billed however compaction ends ---------------------------------------------
#
# `compact_history` folds the history in windows. A failure on the third window does not refund the
# first two, and `compaction_calls` exists precisely so summarizer cost survives a failing turn — so
# that spend has to reach ctx.llm_calls rather than vanish with the traceback.


class _FlakyLLM(FakeLLM):
    """Succeeds for ``ok_windows`` summarizer calls, then fails — a rate limit part-way through."""

    def __init__(self, ok_windows: int) -> None:
        super().__init__([])
        self.ok_windows = ok_windows
        self.calls = 0

    async def _call_streaming(self, prompt, options, tools=None, tool_choice=None):
        self.calls += 1
        if self.calls > self.ok_windows:
            raise RuntimeError("429 rate limit exceeded")
        return await super()._call_streaming(prompt, options, tools, tool_choice)


async def test_a_partway_failure_carries_the_spend_it_already_made():
    llm = _FlakyLLM(ok_windows=2)

    with pytest.raises(CompactionFailed) as raised:
        await compact_history(_long_history(30), llm, keep_tail=4, chunk_size=8)

    assert llm.calls == 3  # two windows summarized, the third died
    assert raised.value.usage.prompt_tokens > 0  # and those two are on the exception
    assert isinstance(raised.value.__cause__, RuntimeError)


async def test_the_adapter_bills_a_partway_compaction_failure():
    """End to end: the turn still fails with the overflow, and the partial spend is attributed."""
    agent = _OverflowingAgent(_handle(["ok"], [], _usage()))
    # The adapter compacts at the default chunk_size=40, which splits this history into two
    # windows — so the summarizer must die on the second to leave one window's spend behind.
    agent.llm = _FlakyLLM(ok_windows=1)

    ctx = TurnContext(
        tenant_id="t", conversation_id="c1", run_input=_run_input(), memory=json.dumps(_long_history(30)).encode()
    )
    with pytest.raises(ContextWindowExceededError) as raised:
        await _collect(RagbitsAgentAdapter(agent_factory=lambda: agent), ctx)

    # the user hears about the context window, not the summarizer's 429 (Group 2's behaviour)
    assert "context window" in str(raised.value)
    # ...and the two windows that succeeded are billed
    compaction_rows = [call for call in ctx.llm_calls if call.get("agent_id") == "compaction"]
    assert compaction_rows
    assert all(row["purpose"] == "compaction" for row in compaction_rows)
    assert sum(row["input_tokens"] for row in compaction_rows) > 0


async def test_a_failure_before_the_first_window_bills_nothing():
    """Nothing was sent, so there is nothing to bill — and the turn still reports the overflow."""
    agent = _OverflowingAgent(_handle(["ok"], [], _usage()))
    agent.llm = _FlakyLLM(ok_windows=0)

    ctx = TurnContext(
        tenant_id="t", conversation_id="c1", run_input=_run_input(), memory=json.dumps(_long_history(30)).encode()
    )
    with pytest.raises(ContextWindowExceededError):
        await _collect(RagbitsAgentAdapter(agent_factory=lambda: agent), ctx)

    assert [call for call in ctx.llm_calls if call.get("agent_id") == "compaction"] == []


def test_the_model_agnostic_adapters_agree_on_what_an_overflow_is():
    """The comment asking humans not to let these drift did not work: ragbits matched
    "too many tokens" and pydantic did not, so the same provider error compacted on one adapter and
    hard-failed the turn on the other. Both drive every provider through a model-agnostic layer
    (LiteLLM, Pydantic AI), so both need every provider's wording.

    The OpenAI adapter is deliberately excluded — it gates on `openai.BadRequestError` before
    reading any text, so it only ever sees OpenAI's own phrasing and its shorter list is correct.
    """
    from rb2.adapters.pydantic.compaction import _MARKERS as pydantic_markers
    from rb2.adapters.ragbits.compaction import _MARKERS as ragbits_markers

    assert set(ragbits_markers) == set(pydantic_markers)
