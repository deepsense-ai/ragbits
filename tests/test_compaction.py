"""Pure tests for the context-window autocompact path (ADR 0015, issue #34) — no DB, no
network. The provider's rejection is simulated (openai ``BadRequestError`` / Pydantic AI
``ModelHTTPError``), the summarizer is a ``FunctionModel``, and the OpenAI compaction endpoint is
a fake client."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from ag_ui.core import EventType, RunAgentInput
from ag_ui.core.types import UserMessage as AguiUserMessage
from memory_helpers import memory_full
from openai import BadRequestError
from pydantic_ai import ModelMessagesTypeAdapter
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import FunctionModel
from rb2.adapters.openai.compaction import compact_input_items
from rb2.adapters.openai.compaction import is_context_limit_error as openai_is_context_limit
from rb2.adapters.pydantic.adapter import PydanticAgentAdapter
from rb2.adapters.pydantic.compaction import (
    _SUMMARY_HEADER,
    CompactionFailed,
    compact_history,
    is_context_limit,
    is_context_limit_error,
    is_context_limit_message,
)
from rb2.core.adapter import ContextWindowExceededError, RunFailure, TurnContext

CONTEXT_BODY = {"error": {"code": "context_length_exceeded", "message": "This model's maximum context length is..."}}


def _history(turns: int, tool_every: int = 0) -> list:
    msgs: list = []
    for i in range(turns):
        msgs.append(ModelRequest(parts=[UserPromptPart(content=f"question {i}")]))
        if tool_every and i % tool_every == 0:
            msgs.append(
                ModelResponse(parts=[ToolCallPart(tool_name="t", args="{}", tool_call_id=f"c{i}")], model_name="m")
            )
            msgs.append(ModelRequest(parts=[ToolReturnPart(tool_name="t", content="out", tool_call_id=f"c{i}")]))
        msgs.append(ModelResponse(parts=[TextPart(content=f"answer {i}")], model_name="m"))
    return msgs


def _summarizer(calls: list) -> FunctionModel:
    def summarize(messages, info):
        calls.append(messages)
        return ModelResponse(parts=[TextPart(content=f"SUMMARY#{len(calls)}")])

    return FunctionModel(function=summarize)


# --- error classification --------------------------------------------------------------------------


def test_pydantic_classifier_matches_only_the_context_rejection():
    assert is_context_limit_error(ModelHTTPError(status_code=400, model_name="m", body=CONTEXT_BODY))
    # Anthropic wording rides the message, not a code
    assert is_context_limit_error(ModelHTTPError(status_code=400, model_name="m", body="prompt is too long: 250000"))
    assert not is_context_limit_error(ModelHTTPError(status_code=400, model_name="m", body="invalid tool schema"))
    assert not is_context_limit_error(ModelHTTPError(status_code=429, model_name="m", body=CONTEXT_BODY))
    assert not is_context_limit_error(RuntimeError("context window"))  # only provider rejections count
    assert is_context_limit_message("status_code: 400 ... context_length_exceeded ...")
    assert not is_context_limit_message("tool execution failed")


@pytest.mark.parametrize(
    ("status", "text", "rescues"),
    [
        (400, "prompt is too long: 250000", True),
        (400, "invalid tool schema", False),
        # The regression this precedence exists to prevent: a rate limit whose body happens to
        # mention a context phrase is NOT an overflow, and must not rewrite the user's history.
        (429, "prompt is too long: 250000", False),
        (500, "this model's maximum context length is 8192", False),
    ],
)
def test_a_typed_rejection_is_judged_by_its_status_not_its_prose(status, text, rescues):
    exc = ModelHTTPError(status_code=status, model_name="m", body=text)
    assert is_context_limit(exc, text) is rescues


@pytest.mark.parametrize(
    ("exc", "text", "rescues"),
    [
        (None, "prompt is too long: 250000", True),
        (None, "tool execution failed", False),
        # A consumer function that wrapped the provider's error in its own: no status code survives,
        # so the text is all there is to go on.
        (RuntimeError("upstream said: context_length_exceeded"), "upstream said: context_length_exceeded", True),
        (RuntimeError("boom"), "boom", False),
    ],
)
def test_an_unclassifiable_failure_falls_back_to_the_message_text(exc, text, rescues):
    assert is_context_limit(exc, text) is rescues


@pytest.mark.parametrize(
    "message",
    [
        # Verified against real provider text (2026-09-03) — see ADR 0065.
        "Input is too long for requested model",  # Bedrock
        "input length and `max_tokens` exceed context limit",  # Bedrock
        "The input token count (461428) exceeds the maximum number of tokens allowed (131072).",  # Google
    ],
)
def test_every_provider_the_adapter_can_drive_is_recognised(message):
    """A model-agnostic adapter that does not know a provider's wording never compacts for it: the
    conversation is dead from the first overflow on, with no signal saying why."""
    assert is_context_limit_message(message)


def test_openai_classifier_matches_only_the_context_rejection():
    def bad_request(body) -> BadRequestError:
        response = httpx.Response(400, request=httpx.Request("POST", "https://api.test/responses"))
        return BadRequestError("the request failed", response=response, body=body)

    assert openai_is_context_limit(bad_request(CONTEXT_BODY["error"]))
    assert openai_is_context_limit(bad_request({"message": "your input exceeds the context window"}))
    assert not openai_is_context_limit(bad_request({"code": "invalid_api_key", "message": "bad key"}))
    assert not openai_is_context_limit(RuntimeError("context_length_exceeded"))  # not a provider 400


# --- Pydantic AI summarization ---------------------------------------------------------------------


async def test_compact_history_folds_head_into_summary_and_keeps_tail():
    calls: list = []
    history = _history(30)  # 60 messages
    compacted, summarizer_responses = await compact_history(history, _summarizer(calls), keep_tail=6, chunk_size=20)

    assert len(calls) == 3  # 54 head messages in 20-message windows
    assert len(summarizer_responses) == 3  # one billable summarizer response per window
    header = compacted[0].parts[0].content
    assert header.startswith(_SUMMARY_HEADER) and "SUMMARY#3" in header
    assert compacted[2:] == history[-6:]  # tail verbatim
    # the compacted list must round-trip like any stored memory blob
    blob = ModelMessagesTypeAdapter.dump_json(compacted)
    assert len(ModelMessagesTypeAdapter.validate_json(blob)) == len(compacted)


async def test_compact_history_never_splits_a_tool_exchange():
    calls: list = []
    history = _history(10, tool_every=1)  # every turn: user, tool call, tool return, answer
    compacted, _ = await compact_history(history, _summarizer(calls), keep_tail=2, chunk_size=100)
    tail = compacted[2:]
    # keep_tail=2 would start the tail on the final answer/tool-return; the boundary walk must
    # extend it back to the turn's opening user message so no return is orphaned from its call
    assert isinstance(tail[0], ModelRequest)
    assert isinstance(tail[0].parts[0], UserPromptPart)
    assert not any(isinstance(p, ToolReturnPart) for p in tail[0].parts)


async def test_compact_history_is_a_noop_when_nothing_precedes_the_tail():
    calls: list = []
    history = _history(2)
    assert await compact_history(history, _summarizer(calls), keep_tail=10) == (history, [])
    assert calls == []


# --- OpenAI compaction call ------------------------------------------------------------------------


async def test_compact_input_items_returns_the_normalized_replacement_list():
    seen: dict = {}

    class FakeResponses:
        async def compact(self, model, input):
            seen["model"], seen["input"] = model, input
            return SimpleNamespace(
                output=[
                    {"type": "compaction", "id": "cmp_1", "encrypted_content": "…"},
                    {"role": "user", "content": "latest question"},
                ]
            )

    items = [{"role": "user", "content": "old"}, {"role": "assistant", "content": "old answer"}]
    out = await compact_input_items(items, "gpt-test", client=SimpleNamespace(responses=FakeResponses()))
    assert seen == {"model": "gpt-test", "input": items}
    assert [item.get("type", item.get("role")) for item in out] == ["compaction", "user"]


# --- the whole rescue, through the Pydantic class adapter (no network) ------------------------------


def _run_input(text: str) -> RunAgentInput:
    return RunAgentInput(
        thread_id="t1",
        run_id="r1",
        messages=[AguiUserMessage(id="u1", role="user", content=text)],
        tools=[],
        context=[],
        state=None,
        forwarded_props=None,
    )


def _ctx(history: list) -> TurnContext:
    return TurnContext(
        tenant_id="t",
        conversation_id="c1",
        run_input=_run_input("and now?"),
        memory=bytes(ModelMessagesTypeAdapter.dump_json(history)),
    )


def _flaky_agent(calls: dict, fail_times: int = 1):
    """An agent whose model rejects the first ``fail_times`` requests as over the context limit."""
    from pydantic_ai import Agent

    async def stream_fn(messages, info):
        calls["runs"] += 1
        if calls["runs"] <= fail_times:
            raise ModelHTTPError(status_code=400, model_name="m", body=CONTEXT_BODY)
        yield "recovered"

    return Agent(FunctionModel(stream_function=stream_fn))


async def test_context_rejection_compacts_and_retries_invisibly():
    calls = {"runs": 0}
    summarizer_calls: list = []
    adapter = PydanticAgentAdapter(agent=_flaky_agent(calls), compaction_model=_summarizer(summarizer_calls))
    ctx = _ctx(_history(20))

    events = [event async for event in adapter.stream(ctx)]

    types = [e.type for e in events]
    assert types.count(EventType.RUN_STARTED) == 1  # the retry's duplicate lifecycle is dropped
    assert types.count(EventType.RUN_FINISHED) == 1
    assert EventType.RUN_ERROR not in types
    assert "recovered" in "".join(e.delta for e in events if e.type == EventType.TEXT_MESSAGE_CONTENT)
    assert calls["runs"] == 2 and summarizer_calls  # failed, compacted, retried
    assert b"SUMMARY#" in memory_full(ctx)  # the retried run's memory builds on the summary
    # the summarizer is a billable call: it must land in llm_calls, tagged and separable from
    # the agent's own rows, or v_cost under-reports the conversations that trigger compaction
    compaction_rows = [c for c in ctx.llm_calls if c.get("agent_id") == "compaction"]
    assert len(compaction_rows) == len(summarizer_calls)
    assert len(ctx.llm_calls) > len(compaction_rows)  # the retried run's own rows too


async def test_a_rate_limit_mentioning_the_context_never_rewrites_the_history():
    """The status gate, end to end through the real SDK stream.

    Before the typed check was wired, the rescue read only ``RunErrorEvent.message`` — so this 429,
    whose body carries a context phrase, compacted the conversation and told the user to resend.
    This test is also what catches Pydantic AI moving off the ``on_error`` hook the rescue reads
    the exception from: lose that seam and the 429 silently starts rewriting memory again.
    """
    from pydantic_ai import Agent

    async def stream_fn(messages, info):
        raise ModelHTTPError(status_code=429, model_name="m", body=CONTEXT_BODY)
        yield  # pragma: no cover

    summarizer_calls: list = []
    adapter = PydanticAgentAdapter(
        agent=Agent(FunctionModel(stream_function=stream_fn)),
        compaction_model=_summarizer(summarizer_calls),
    )
    ctx = _ctx(_history(20))

    events = [event async for event in adapter.stream(ctx)]

    assert events[-1].type == EventType.RUN_ERROR  # the rate limit reaches the client as itself
    assert not summarizer_calls  # no needless (billable) compaction call
    assert memory_full(ctx) is None  # and above all, the stored history is untouched


@pytest.mark.parametrize("status", [429, 500])
async def test_the_function_shape_preserves_history_for_non_context_http_errors(monkeypatch, status):
    from rb2.adapters.pydantic import adapter as adapter_module
    from rb2.adapters.pydantic.adapter import PydanticFunctionAdapter

    async def unexpected_compaction(*args):
        pytest.fail("A non-context HTTP error must not compact stored history")

    monkeypatch.setattr(adapter_module, "compact_history", unexpected_compaction)

    async def fn(user_input, agui_history, agent_history, user_context, settings):
        raise ModelHTTPError(status_code=status, model_name="m", body=CONTEXT_BODY)
        yield  # pragma: no cover

    ctx = _ctx(_history(20))
    events = [event async for event in PydanticFunctionAdapter(fn=fn).stream(ctx)]

    assert events[-1].type == EventType.RUN_ERROR
    assert str(status) in events[-1].message
    assert memory_full(ctx) is None


async def test_the_function_shape_rescues_an_overflow_its_own_code_wrapped(monkeypatch):
    """A consumer function may swallow the provider's ``ModelHTTPError`` and raise its own. Nothing
    typed survives that, so the message fallback is what keeps the rescue working — which is why the
    text path is kept rather than deleted once the typed check landed.

    ``compact_history`` is patched so the test is about the rescue firing, not the summarizer: without
    ``compaction_model`` this adapter resolves its summarizer to the bare stored name ``m``.
    """
    from pydantic_ai import Agent
    from rb2.adapters.pydantic import adapter as adapter_module
    from rb2.adapters.pydantic.adapter import PydanticFunctionAdapter

    compacted_with: list = []

    async def _compact(history, model):
        compacted_with.append(model)
        return [ModelRequest(parts=[UserPromptPart(content=f"{_SUMMARY_HEADER}\nshort")])], []

    monkeypatch.setattr(adapter_module, "compact_history", _compact)

    async def fn(user_input, agui_history, agent_history, user_context, settings):
        async def stream_fn(messages, info):
            raise ModelHTTPError(status_code=400, model_name="m", body=CONTEXT_BODY)
            yield  # pragma: no cover

        agent = Agent(FunctionModel(stream_function=stream_fn))
        try:
            async with agent.run_stream(user_input, message_history=agent_history) as result:
                yield result
        except ModelHTTPError as exc:
            # The typed exception does not survive this — only the text does.
            raise RuntimeError(f"the research step failed: {exc}") from exc

    ctx = _ctx(_history(20))  # carries a ModelResponse, so a rescue model resolves

    with pytest.raises(ContextWindowExceededError):
        async for _ in PydanticFunctionAdapter(fn=fn).stream(ctx):
            pass

    assert compacted_with  # the rescue fired off the message text alone
    assert _SUMMARY_HEADER.encode() in memory_full(ctx)


async def test_second_rejection_after_compaction_gives_up_with_the_sdk_error():
    """One rescue per turn: if even the compacted history is rejected, the SDK's RUN_ERROR flows."""
    calls = {"runs": 0}
    adapter = PydanticAgentAdapter(agent=_flaky_agent(calls, fail_times=2), compaction_model=_summarizer([]))
    events = [event async for event in adapter.stream(_ctx(_history(20)))]
    assert calls["runs"] == 2
    assert events[-1].type == EventType.RUN_ERROR


async def test_autocompact_off_passes_the_sdk_error_through():
    calls = {"runs": 0}
    adapter = PydanticAgentAdapter(agent=_flaky_agent(calls), autocompact=False)
    events = [event async for event in adapter.stream(_ctx(_history(20)))]
    assert calls["runs"] == 1
    assert any(e.type == EventType.RUN_ERROR for e in events)


async def test_the_class_adapter_does_not_retry_a_request_compaction_cannot_shrink():
    """With nothing before the recent tail to fold, `compact_history` hands the history straight
    back — so a retry would re-send a byte-identical request to the model that just refused it."""
    calls = {"runs": 0}
    summarizer_calls: list = []
    adapter = PydanticAgentAdapter(
        agent=_flaky_agent(calls, fail_times=2), compaction_model=_summarizer(summarizer_calls)
    )
    ctx = _ctx(_history(1))  # too short for _tail_start to leave a head

    with pytest.raises(ContextWindowExceededError, match="too large"):
        async for _ in adapter.stream(ctx):
            pass

    assert calls["runs"] == 1  # it did NOT buy a second doomed run
    assert summarizer_calls == []  # and never called the summarizer
    assert memory_full(ctx) is None  # nor rewrote memory to itself


def _dying_summarizer(ok_windows: int = 0) -> FunctionModel:
    """A summarizer that answers ``ok_windows`` windows and then fails the way a rate limit does."""
    calls = {"n": 0}

    def summarize(messages, info):
        calls["n"] += 1
        if calls["n"] > ok_windows:
            raise ModelHTTPError(status_code=429, model_name="m", body="rate limit exceeded")
        return ModelResponse(parts=[TextPart(content=f"SUMMARY#{calls['n']}")])

    return FunctionModel(function=summarize)


async def test_a_failed_summarizer_does_not_advise_sending_a_shorter_message():
    """The summarizer died, so the history was never compacted — and the two things the "too large"
    message tells the user to do are both wrong here. Nothing established that this message overflows
    on its own, and sending a shorter one does not fix a summarizer that is simply unavailable.

    This shipped as the `_TOO_LARGE_TO_COMPACT` text, which the ragbits adapter had already split
    into a distinct constant for exactly this case — so the same failure gave a user different (and
    on one adapter, unusable) advice depending on which SDK the app happened to run on.
    """
    calls = {"runs": 0}
    adapter = PydanticAgentAdapter(agent=_flaky_agent(calls), compaction_model=_dying_summarizer())
    ctx = _ctx(_history(20))

    with pytest.raises(ContextWindowExceededError) as raised:
        async for _ in adapter.stream(ctx):
            pass

    assert "could not be summarized" in str(raised.value)
    assert "shorter message" not in str(raised.value)
    assert calls["runs"] == 1  # no doomed retry: the history is exactly as long as it was


async def test_the_two_model_agnostic_adapters_give_the_same_advice_when_compaction_is_unavailable():
    """Sibling to `test_the_model_agnostic_adapters_agree_on_what_an_overflow_is` in the ragbits
    suite. Same failure, same user, so it must not matter which SDK the app runs on — and a shared
    comment is what already failed to hold the overflow markers together."""
    from rb2.adapters.pydantic.adapter import _COMPACTION_UNAVAILABLE as pydantic_message
    from rb2.adapters.ragbits.adapter import _COMPACTION_UNAVAILABLE as ragbits_message

    assert pydantic_message == ragbits_message


async def test_the_function_shape_leaves_memory_alone_when_it_cannot_shorten_it():
    """Storing the same history back would leave every later turn failing identically, with the
    rescue firing each time and nothing to show for it."""
    from pydantic_ai import Agent
    from rb2.adapters.pydantic.adapter import PydanticFunctionAdapter

    async def fn(user_input, agui_history, agent_history, user_context, settings):
        async def stream_fn(messages, info):
            raise ModelHTTPError(status_code=400, model_name="m", body=CONTEXT_BODY)
            yield  # pragma: no cover

        agent = Agent(FunctionModel(stream_function=stream_fn))
        async with agent.run_stream(user_input, message_history=agent_history) as result:
            yield result

    ctx = _ctx(_history(1))
    with pytest.raises(ContextWindowExceededError, match="too large"):
        async for _ in PydanticFunctionAdapter(fn=fn).stream(ctx):
            pass

    assert memory_full(ctx) is None


async def test_the_function_shape_also_reports_an_unavailable_summarizer_as_itself(monkeypatch):
    """The second use of the same constant, and the shape with the most to lose by getting it wrong:
    a consumer function cannot be re-run, so the rescue is memory-only — and when the summarizer dies
    there is no shortened memory either. Saying so accurately is all this turn can still get right.

    `compact_history` is patched rather than driven through a failing ``compaction_model`` — and
    what is under test is the adapter's handling of the failure, not the summarizer's own.
    """
    from pydantic_ai import Agent
    from rb2.adapters.pydantic import adapter as adapter_module
    from rb2.adapters.pydantic.adapter import PydanticFunctionAdapter

    async def _dies(history, model):
        raise CompactionFailed([])

    monkeypatch.setattr(adapter_module, "compact_history", _dies)

    async def fn(user_input, agui_history, agent_history, user_context, settings):
        async def stream_fn(messages, info):
            raise ModelHTTPError(status_code=400, model_name="m", body=CONTEXT_BODY)
            yield  # pragma: no cover

        agent = Agent(FunctionModel(stream_function=stream_fn))
        async with agent.run_stream(user_input, message_history=agent_history) as result:
            yield result

    ctx = _ctx(_history(20))  # carries a ModelResponse, so a rescue model resolves and the rescue runs

    with pytest.raises(ContextWindowExceededError) as raised:
        async for _ in PydanticFunctionAdapter(fn=fn).stream(ctx):
            pass

    assert "could not be summarized" in str(raised.value)
    assert "shorter message" not in str(raised.value)
    assert memory_full(ctx) is None  # nothing was compacted, so nothing may be persisted as if it was


async def test_mid_reply_rejection_compacts_memory_and_fails_readably():
    """Content already streamed -> no silent re-run; memory is compacted for the next message and
    the turn fails with the user-facing ContextWindowExceededError."""
    calls = {"runs": 0}

    from pydantic_ai import Agent

    async def stream_fn(messages, info):
        calls["runs"] += 1
        yield "partial answer, then "
        raise ModelHTTPError(status_code=400, model_name="m", body=CONTEXT_BODY)

    adapter = PydanticAgentAdapter(
        agent=Agent(FunctionModel(stream_function=stream_fn)), compaction_model=_summarizer([])
    )
    ctx = _ctx(_history(20))

    with pytest.raises(ContextWindowExceededError, match="send your message again"):
        async for _ in adapter.stream(ctx):
            pass

    assert calls["runs"] == 1  # never re-run once content reached the client
    assert memory_full(ctx) is not None and b"SUMMARY#1" in bytes(memory_full(ctx))
    # the turn fails by design, so llm_calls is the only channel still carrying this spend
    assert [c.get("agent_id") for c in ctx.llm_calls] == ["compaction"]


async def test_compact_history_reports_an_unresolvable_model_as_an_unavailable_summarizer():
    with pytest.raises(CompactionFailed):
        await compact_history(_history(20), "no-provider-prefix-model")


def _overflowing_fn():
    from pydantic_ai import Agent

    async def fn(user_input, agui_history, agent_history, user_context, settings):
        async def stream_fn(messages, info):
            raise ModelHTTPError(status_code=400, model_name="m", body=CONTEXT_BODY)
            yield  # pragma: no cover

        agent = Agent(FunctionModel(stream_function=stream_fn))
        async with agent.run_stream(user_input, message_history=agent_history) as result:
            yield result

    return fn


async def test_the_function_shape_compacts_with_the_consumer_summarizer():
    """A consumer that builds its own ``Model`` (a gateway, a custom provider) stores responses whose
    ``model_name`` is bare, so the stored name cannot drive the summarizer; ``compaction_model`` can."""
    from rb2.adapters.pydantic.adapter import PydanticFunctionAdapter

    calls: list = []
    adapter = PydanticFunctionAdapter(fn=_overflowing_fn(), compaction_model=_summarizer(calls))
    ctx = _ctx(_history(20))

    with pytest.raises(ContextWindowExceededError, match="send your message again"):
        async for _ in adapter.stream(ctx):
            pass

    assert calls
    assert b"SUMMARY#" in bytes(memory_full(ctx))
    assert {c.get("agent_id") for c in ctx.llm_calls} == {"compaction"}


async def test_the_function_shape_reports_a_bare_stored_model_name_as_an_unavailable_summarizer():
    """Without ``compaction_model`` the rescue falls back to the stored name — here the bare ``m`` of
    ``_history`` — which the SDK cannot resolve. That is an unavailable summarizer, not a crash."""
    from rb2.adapters.pydantic.adapter import PydanticFunctionAdapter

    ctx = _ctx(_history(20))

    with pytest.raises(ContextWindowExceededError, match="could not be summarized"):
        async for _ in PydanticFunctionAdapter(fn=_overflowing_fn()).stream(ctx):
            pass

    assert memory_full(ctx) is None


def test_an_applications_own_failure_is_never_an_overflow():
    """A ``RunFailure`` is the application's verdict, even when its prose mentions the context (ADR 0190)."""
    text = "You've reached the context limit for this document."
    assert not is_context_limit(RunFailure(text, code="app.limit"), text)
