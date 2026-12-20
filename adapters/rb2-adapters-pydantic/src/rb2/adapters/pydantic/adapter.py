"""Pydantic AI → AG-UI: event translation + the serving orchestration for this framework.

Everything Pydantic-AI-specific about serving lives here, behind the SDK-agnostic
``rb2.core.adapter.AgentAdapter`` contract:

- **memory in**: the conversation's journal materializes to a serialized ``ModelMessage`` list; it
  becomes ``message_history=`` (class adapter) or the ``agent_history`` argument (function adapter).
- **events out**: framework-native events are translated to AG-UI by the SDK's own machinery
  (``AGUIAdapter`` / ``AGUIEventStream``) — RUN_STARTED..RUN_FINISHED included.
- **memory out**: after the run, only the turn's delta lands in the journal — the class adapter
  cuts it here (it knows when compaction rewrote history); the function shape hands back the full
  ``result.all_messages()`` and the serve layer prefix-cuts it at persist time.
- **usage out**: per-model-call rows come from the turn's ``ModelResponse``s via the same extractor
  the history runner uses, and a ``ragbits.usage`` CUSTOM event is appended for the UI.

Two shapes are supported:

- ``PydanticAgentAdapter`` — bring your own ``Agent`` object; the SDK runs it from the AG-UI input.
- ``PydanticFunctionAdapter`` — bring a function (registered via ``app.agent``) that
  runs the agent itself and yields the *native* event stream from ``Agent.run_stream_events``.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import AbstractAsyncContextManager, aclosing
from dataclasses import dataclass
from typing import Any, TypeVar, cast

from ag_ui.core import (
    BaseEvent,
    EventType,
    RunErrorEvent,
    RunFinishedEvent,
    RunFinishedInterruptOutcome,
    TextInputContent,
    UserMessage,
)
from pydantic_ai import Agent, AgentRunResultEvent, CapabilityEvent, DeferredToolRequests, ModelMessagesTypeAdapter
from pydantic_ai.agent import AgentRunResult
from pydantic_ai.messages import ModelResponse, UserContent, UserPromptPart
from pydantic_ai.ui import NativeEvent
from pydantic_ai.ui.ag_ui import AGUIAdapter, AGUIEventStream

# The extraction logic is shared with the history runner on purpose: billing-semantics
# normalisation (cache reads subtracted from OpenAI input) must not fork.
from rb2.adapter import (
    AdapterCut,
    AgentRegistration,
    AgentRunner,
    AppCut,
    ArtifactSink,
    ContextWindowExceededError,
    FunctionAdapter,
    MemoryStamp,
    Rewritten,
    RunFailure,
    TurnContext,
    UserContext,
    drain_artifacts,
    journal_delta,
    newest_user_messages,
    reset_artifact_sink,
    sdk_version,
    set_artifact_sink,
    usage_by_model_from_calls,
    usage_event,
)

from .compaction import CompactionFailed, compact_history, is_context_limit
from .context import context_agui_event
from .questions import (
    deferred_tool_results,
    is_questionnaire,
    questionnaire_interrupt,
    reset_resume_entries,
    set_resume_entries,
)
from .recording import llm_call_rows
from .runner import _compaction_llm_calls, _usage_dict

logger = logging.getLogger("serve")

_COMPACTED_MID_REPLY = (
    "The conversation grew past the model's context window mid-reply. Its history has been "
    "compacted to fit — please send your message again."
)

#: The other overflow: nothing older than the recent tail to fold, so compaction is a no-op and
#: "send it again" would be wrong advice. Says what would actually help instead.
_TOO_LARGE_TO_COMPACT = (
    "This message is too large for the model's context window on its own, so shortening the earlier "
    "conversation cannot help — please try a shorter message or a smaller attachment."
)

#: The third case: the conversation overflowed *and* the summarizer that would have rescued it could
#: not run (rate limit, provider outage). Distinct from `_TOO_LARGE_TO_COMPACT` because the advice
#: differs on both halves — nothing established that this message overflows on its own, and the one
#: fix it offers (send something shorter) does not address a summarizer that is simply unavailable.
#: Worded identically to the ragbits adapter's constant of the same name: the two adapters answer the
#: same failure, so a user must not get different advice depending on which SDK the app happens to
#: run on.
_COMPACTION_UNAVAILABLE = (
    "The conversation grew past the model's context window, and it could not be summarized just now "
    "— please try again in a moment, or start a new conversation."
)

# Stamped onto every journal row this adapter writes: entries freeze the wire format of the SDK
# version that produced them (same rule as messages.sdk_version on the runner path).
_SDK_VERSION = sdk_version("pydantic-ai", "pydantic-ai-slim")


class _ClassifyingEventStream(AGUIEventStream):
    """An ``AGUIEventStream`` that keeps the run exception the SDK is about to throw away.

    Pydantic AI ends a failed run with ``RunErrorEvent(message=str(error))`` and drops the exception
    object, so the compaction rescue used to classify an overflow from that text alone — with no
    status code to gate on, a 429 whose body happened to mention a context phrase would rewrite the
    user's stored history. ``on_error`` is the SDK's own hook and still receives the typed
    exception, so the rescue reads it from here and only falls back to the text when there is no
    ``ModelHTTPError`` to read. See ``compaction.is_context_limit``.
    """

    run_error: Exception | None = None

    async def on_error(self, error: Exception) -> AsyncIterator[BaseEvent]:
        self.run_error = error
        async for event in super().on_error(error):
            # The SDK's RUN_ERROR has no code; an application's own failure keeps its code.
            if isinstance(event, RunErrorEvent) and isinstance(error, RunFailure):
                yield event.model_copy(update={"code": error.code})
            else:
                yield event


class _ClassifyingAGUIAdapter(AGUIAdapter):
    """``AGUIAdapter`` whose event stream is a :class:`_ClassifyingEventStream`, kept reachable.

    ``run_stream`` builds its event stream internally and never hands it back, so the rescue has no
    way to read the exception off it. Overriding the SDK's own factory keeps every bit of
    ``run_stream``'s plumbing (version negotiation, ``on_complete``, native-stream construction)
    while retaining the instance — the alternative, driving ``transform_stream`` over
    ``run_stream_native`` by hand, would freeze today's ``accept``/``ag_ui_version`` defaults into
    this repo.
    """

    event_stream: _ClassifyingEventStream | None = None

    def build_event_stream(self) -> _ClassifyingEventStream:
        self.event_stream = _ClassifyingEventStream(
            self.run_input, accept=self.accept, ag_ui_version=self.ag_ui_version
        )
        return self.event_stream


class _PassThroughEventStream(_ClassifyingEventStream):
    """An ``AGUIEventStream`` that also forwards ready-made AG-UI events the function yields.

    The SDK's ``transform_stream`` only knows how to translate Pydantic-AI-native events; any raw
    ``ag_ui.core.BaseEvent`` yielded into it is dropped (its ``handle_event`` has a ``case _: pass``).
    A multi-agent function that wants to stream its *own* wire events — e.g. a live subagent-progress
    card while the fan-out runs — yields them inline alongside the native stream. This subclass lets
    those through verbatim (stamped like every other AG-UI event), so ordering, the RUN_STARTED/
    RUN_FINISHED lifecycle, and the ``on_complete`` usage hook all stay exactly as the base provides.
    """

    #: The output of the turn's last run — a ``DeferredToolRequests`` when it ended on ``ask_user``.
    last_output: Any = None

    async def handle_run_result(self, event: AgentRunResultEvent) -> AsyncIterator[BaseEvent]:
        self.last_output = event.result.output
        async for agui_event in super().handle_run_result(event):
            yield agui_event

    async def after_stream(self) -> AsyncIterator[BaseEvent]:
        # A run that ended on `ask_user` finishes with a questionnaire interrupt (the SDK turns only
        # approvals into interrupts; a deferred call it would report as merely pending).
        async for event in super().after_stream():
            if isinstance(event, RunFinishedEvent):
                event = self._with_questions(event)
            yield event

    def _with_questions(self, event: RunFinishedEvent) -> RunFinishedEvent:
        output = self.last_output
        if not isinstance(output, DeferredToolRequests):
            return event
        asks = [questionnaire_interrupt(call) for call in output.calls if is_questionnaire(call, output.metadata)]
        if not asks:
            return event
        outcome = event.outcome
        interrupts = list(outcome.interrupts) if isinstance(outcome, RunFinishedInterruptOutcome) else []
        return event.model_copy(update={"outcome": RunFinishedInterruptOutcome(interrupts=[*interrupts, *asks])})

    async def handle_capability_event(self, event: CapabilityEvent) -> AsyncIterator[BaseEvent]:
        # The SDK drops capability events; context management's reach the chat.
        custom = context_agui_event(event)
        if custom is not None:
            yield custom

    async def handle_event(self, event: NativeEvent | BaseEvent) -> AsyncIterator[BaseEvent]:
        if isinstance(event, BaseEvent):
            if event.timestamp is None:
                event.timestamp = self._get_timestamp()
            yield event
            return
        async for agui_event in super().handle_event(event):
            yield agui_event


def _sum_usage(base: dict, extra: dict) -> dict:
    """Add the integer counters of two ``_usage_dict`` maps key-wise (missing keys count as 0)."""
    return {k: base.get(k, 0) + extra.get(k, 0) for k in base.keys() | extra.keys()}


def _finalize(
    ctx: TurnContext,
    result: AgentRunResult,
    history_rewritten: bool = False,
    cut_delta: bool = False,
) -> None:
    """Fold one completed run into the TurnContext outputs (memory, usage, llm_calls).

    Called once per ``AgentRunResultEvent`` in the turn's stream, so a turn may span several runs
    (a multi-agent fan-out yields a result event per sub-run). Usage and
    ``llm_calls`` *accumulate* across those runs so the whole turn's cost is recorded; memory,
    provider, and model are *last-wins* so the final (memory-defining) run sets what continues.
    Single-run agents finalize once from empty defaults, so accumulate == the old overwrite.

    The class adapter compares the complete result to the original serialized memory.
    SDK history processors may change even an equal-length prefix. The user request
    arrives through message_history, so new_messages() alone would lose it.
    Function runs leave the final, last-wins cut to the serve layer.
    """
    responses = [m for m in result.new_messages() if isinstance(m, ModelResponse)]
    # last-wins: the final run's history is the conversation's continuation memory
    full = bytes(ModelMessagesTypeAdapter.dump_json(result.all_messages()))
    stamp = MemoryStamp(sdk="pydantic_ai", version=_SDK_VERSION)
    if history_rewritten:
        ctx.memory_outcome = Rewritten(full=full, stamp=stamp)
    elif cut_delta:
        kind, payload = journal_delta(json.loads(ctx.memory) if ctx.memory else [], json.loads(full))
        if kind == "entry":
            ctx.memory_outcome = AdapterCut(full=full, entries=(payload,), stamp=stamp)
        else:
            ctx.memory_outcome = Rewritten(full=full, stamp=stamp)
    else:
        ctx.memory_outcome = AppCut(full=full, stamp=stamp)
    if responses:
        ctx.provider = responses[-1].provider_name
        ctx.model = responses[-1].model_name
    # accumulate: every run's calls + usage count toward the turn's turns/llm_calls
    ctx.llm_calls = ctx.llm_calls + llm_call_rows(responses)
    ctx.usage = _sum_usage(ctx.usage, _usage_dict(result.usage))


@dataclass
class PydanticAgentAdapter:
    """Serves any user-supplied Pydantic AI ``Agent`` — the "bring your own agent" shape."""

    agent: Agent
    # Reactive context-window rescue: when the provider rejects the run as too
    # long, fold the old history into a summary (``compaction.compact_history``) and retry the
    # run once. The summary is a model call; it uses the agent's own model unless overridden.
    autocompact: bool = True
    compaction_model: Any = None

    framework = "pydantic_ai"
    sdk: str = "pydantic_ai"
    # Pydantic AI's AG-UI conversion reads every AG-UI multimodal part type.
    attachment_kinds = frozenset({"image", "audio", "video", "document"})

    def stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        return self._stream(ctx)

    async def _stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        history = list(ModelMessagesTypeAdapter.validate_json(ctx.memory)) if ctx.memory else []

        # Even with an empty journal, replay is display history. Only the new
        # message went through admission as input for this model request.
        run_input = ctx.run_input.model_copy(update={"messages": newest_user_messages(ctx.run_input)})

        async def on_complete(result: AgentRunResult) -> AsyncIterator[BaseEvent]:
            # A successful retry after compaction ran on rewritten history — that must land as a
            # checkpoint, not an entry (the old journal rows no longer prefix it).
            _finalize(ctx, result, history_rewritten=compacted, cut_delta=True)
            yield usage_event(usage_by_model_from_calls(ctx.llm_calls))
            # Files a tool produced via rb2.emit_artifact ride out just before RUN_FINISHED.
            async for event in drain_artifacts(ctx):
                yield event

        # The SDK's event stream swallows run exceptions and ends with a RUN_ERROR event, so the
        # context-window rescue triggers on that event, not on an except:. One rescue per turn.
        compacted = False
        retrying = False
        emitted_content = False  # anything beyond RUN_STARTED already reached the client
        while True:
            agui = _ClassifyingAGUIAdapter(agent=self.agent, run_input=run_input)
            stream = agui.run_stream(message_history=history, on_complete=on_complete)
            rescue = False
            dropped_started = False
            # The sink must be live before the agent runs so tool code (which calls emit_artifact)
            # can reach it; on_complete drains it while the ContextVar is still set.
            token = set_artifact_sink(ArtifactSink())
            try:
                async for event in stream:
                    if (
                        self.autocompact
                        and not compacted
                        and isinstance(event, RunErrorEvent)
                        # A fresh adapter per iteration, so the retry never reads the first
                        # attempt's exception.
                        and is_context_limit(agui.event_stream.run_error if agui.event_stream else None, event.message)
                    ):
                        rescue = True
                        # Swallow the SDK's error tail by draining, not aclose(): the stream's
                        # cleanup still yields trailing events, and closing a generator that
                        # yields during GeneratorExit is a RuntimeError.
                        async for _ in stream:
                            pass
                        break
                    if retrying and not dropped_started and event.type == EventType.RUN_STARTED:
                        dropped_started = True  # the client saw the first attempt's RUN_STARTED
                        continue
                    if event.type != EventType.RUN_STARTED:
                        emitted_content = True
                    yield event
            finally:
                reset_artifact_sink(token)
            if not rescue:
                return

            compacted = True
            logger.info("context window exceeded (conversation=%s) — compacting", ctx.conversation_id)
            model = self.compaction_model if self.compaction_model is not None else self.agent.model
            try:
                compacted_history, summarizer_responses = await compact_history(history, model)
            except CompactionFailed as failed:
                # The windows that completed before the summarizer died are real spend; bill them,
                # then report the overflow rather than the summarizer's own error — the user can act
                # on "too long", not on a rate limit they never triggered.
                ctx.llm_calls = ctx.llm_calls + _compaction_llm_calls(failed.responses)
                logger.exception("compaction failed (conversation=%s)", ctx.conversation_id)
                raise ContextWindowExceededError(_COMPACTION_UNAVAILABLE) from failed
            # The summarizer's spend is the turn's, whether or not the retry below succeeds.
            ctx.llm_calls = ctx.llm_calls + _compaction_llm_calls(summarizer_responses)
            if compacted_history is history:
                # Nothing before the recent tail to fold: the overflow *is* the tail — one pasted
                # document, one inline image. Retrying would re-send a byte-identical request to the
                # model that just refused it, so fail here instead of buying a second guaranteed
                # rejection, and say what would actually help. Compared before the copy below, which
                # is what makes the identity check meaningful.
                logger.warning(
                    "context window exceeded but the history cannot be compacted (conversation=%s) "
                    "— the latest message overflows on its own",
                    ctx.conversation_id,
                )
                raise ContextWindowExceededError(_TOO_LARGE_TO_COMPACT)
            history = list(compacted_history)
            # Persisted even if this turn stays failed — the app stores memory on error turns,
            # so the user's next message runs against the shortened history.
            ctx.memory_outcome = Rewritten(  # compaction rewrote history
                full=bytes(ModelMessagesTypeAdapter.dump_json(history)),
                stamp=MemoryStamp(sdk="pydantic_ai", version=_SDK_VERSION),
            )
            if emitted_content:
                # Part of the reply already reached the user; re-running would duplicate it.
                raise ContextWindowExceededError(_COMPACTED_MID_REPLY)
            retrying = True


@dataclass
class PydanticFunctionAdapter(FunctionAdapter):
    """Serves a function registered with ``app.agent``.

    The function declares the inputs it needs from ``app.agent`` — with
    ``agent_history`` already deserialized to a native ``ModelMessage`` list — runs its agent
    however it likes, and yields the native stream from ``Agent.run_stream_events``. This adapter
    translates that stream to AG-UI events and harvests memory/usage from each
    ``AgentRunResultEvent`` it carries.

    A turn may span **several** runs: a multi-agent function fans out and yields one
    ``AgentRunResultEvent`` per sub-run (plus the final streamed run). ``_finalize`` accumulates
    usage/``llm_calls`` across all of them and takes memory from the last.

    The function may also yield ready-made ``ag_ui.core.BaseEvent``s inline with the native stream;
    ``_PassThroughEventStream`` forwards them verbatim, so a fan-out can stream its own progress (a
    live subagent-activity card) instead of leaving the sub-runs invisible.
    """

    # The registration name: what the conversation pins to and what usage rows are tagged with.
    framework = "pydantic_ai"
    sdk: str = "pydantic_ai"
    # The summarizer of the overflow rescue. Without it the rescue falls back to the model name of
    # the newest stored response, which only resolves when it carries a provider prefix
    # ("openai:gpt-…"); a consumer that builds its own ``Model`` (a gateway, a custom provider)
    # passes that model here.
    compaction_model: Any = None

    # The function shape journals too — but the delta cut happens in the serve layer (a prefix
    # check of the full state against the loaded memory): a multi-run turn finalizes last-wins per
    # sub-run, so only the final state is delta-worthy, and consumer code may have edited the
    # history it was handed. Hence this adapter answers with AppCut and never cuts a delta,
    # entries/checkpoint.

    def stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        return self._stream(ctx)

    async def _stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        history = list(ModelMessagesTypeAdapter.validate_json(ctx.memory)) if ctx.memory else []
        run_input = ctx.run_input
        # The answers to an `ask_user` form the previous run ended on, for `deferred_tool_results`.
        resume_token = set_resume_entries(getattr(run_input, "resume", None))

        async def on_complete(result: AgentRunResult) -> AsyncIterator[BaseEvent]:
            _finalize(ctx, result)
            yield usage_event(usage_by_model_from_calls(ctx.llm_calls))
            async for event in drain_artifacts(ctx):
                yield event

        # A pass-through stream so the function may interleave its own AG-UI events (e.g. a live
        # subagent-progress card) with the SDK-native stream it yields. The artifact
        # sink must be live before the function runs so tool code (emit_artifact) can reach it.
        event_stream = _PassThroughEventStream(run_input=run_input)
        token = set_artifact_sink(ArtifactSink())
        rescue_model: Any = None
        try:
            async with (
                self.agent_stream(ctx, agent_history=history) as native_events,
                aclosing(
                    cast(AsyncGenerator[BaseEvent, None], event_stream.transform_stream(native_events, on_complete))
                ) as stream,
            ):
                async for event in stream:
                    if isinstance(event, RunErrorEvent) and is_context_limit(event_stream.run_error, event.message):
                        # A consumer function cannot be safely re-run (its side effects already
                        # happened), so the rescue is memory-only: compact the stored history so the
                        # user's NEXT message fits, and fail this turn readably. The summarizer is
                        # ``compaction_model``, else the model name of the newest stored response; a
                        # first-turn failure has no history to fold, and falls through to the SDK's
                        # own RUN_ERROR.
                        rescue_model = (
                            self.compaction_model
                            if self.compaction_model is not None and history
                            else next(
                                (
                                    m.model_name
                                    for m in reversed(history)
                                    if isinstance(m, ModelResponse) and m.model_name
                                ),
                                None,
                            )
                        )
                        if rescue_model:
                            async for _ in stream:  # drain the SDK's error tail (aclose would RuntimeError)
                                pass
                            break
                    yield event
        finally:
            reset_artifact_sink(token)
            reset_resume_entries(resume_token)
        if rescue_model:
            logger.info("context window exceeded (conversation=%s) — compacting", ctx.conversation_id)
            try:
                compacted, summarizer_responses = await compact_history(history, rescue_model)
            except CompactionFailed as failed:
                ctx.llm_calls = ctx.llm_calls + _compaction_llm_calls(failed.responses)
                logger.exception("compaction failed (conversation=%s)", ctx.conversation_id)
                raise ContextWindowExceededError(_COMPACTION_UNAVAILABLE) from failed
            # This turn fails by design (the function cannot be re-run), so llm_calls is the only
            # channel left that still records the summarizer's cost — see _compaction_llm_calls.
            ctx.llm_calls = ctx.llm_calls + _compaction_llm_calls(summarizer_responses)
            if compacted is history:
                # Nothing before the recent tail to fold — see the class adapter above. Rewriting
                # the memory to itself would leave every later turn failing identically with no
                # signal, so leave it untouched and say what would actually help.
                logger.warning(
                    "context window exceeded but the history cannot be compacted (conversation=%s) "
                    "— the latest message overflows on its own",
                    ctx.conversation_id,
                )
                raise ContextWindowExceededError(_TOO_LARGE_TO_COMPACT)
            # The function shape cuts no delta of its own: the serve layer prefix-checks this state.
            ctx.memory_outcome = AppCut(
                full=bytes(ModelMessagesTypeAdapter.dump_json(compacted)),
                stamp=MemoryStamp(sdk="pydantic_ai", version=_SDK_VERSION),
            )
            raise ContextWindowExceededError(_COMPACTED_MID_REPLY)


_Event = TypeVar("_Event")


async def stream_run(run: AbstractAsyncContextManager[AsyncIterator[_Event]]) -> AsyncGenerator[_Event, None]:
    """Return ``stream_run(agent.run_stream_events(...))`` from a regular agent function.

    Keep the SDK context open while streaming, including the final result event.
    """
    async with run as events:
        async for event in events:
            yield event


def build_input(text: str, user_context: UserContext) -> str | list[UserContent]:
    """Combine the current turn's text and files using Pydantic AI's native AG-UI conversion."""
    if not user_context.attachments:
        return text
    # Only the content and its declared media type are input. Keep client metadata
    # out of SDK-specific download options and normalize inline data URIs.
    files = []
    for part in user_context.attachments:
        source = part.source
        if source.type not in ("data", "url"):
            raise ValueError("Attachments require inline data or a URL")
        if source.type == "data" and source.value.startswith("data:") and ";base64," in source.value:
            source = source.model_copy(update={"value": source.value.split(";base64,", 1)[1]})
        files.append(part.model_copy(update={"source": source, "metadata": None}))
    message = UserMessage(id="input", content=[TextInputContent(text=text), *files] if text else files)
    (request,) = AGUIAdapter.load_messages([message])
    (prompt,) = request.parts
    if not isinstance(prompt, UserPromptPart):
        raise ValueError("Expected a user prompt from the AG-UI adapter")
    return prompt.content if isinstance(prompt.content, str) else list(prompt.content)


def _run_agent(agent: Agent, text: str, history: list, context: UserContext) -> AsyncIterator[Any]:
    # The answers to an `ask_user` form the previous run ended on, as that call's result — the
    # same call an agent function makes, so `add_agent` resumes a questionnaire too.
    results = deferred_tool_results(history)
    prompt: str | list[UserContent] | None = build_input(text, context)
    if results is not None and not prompt:
        # A resume carries no new message: the answers are the input. An empty user prompt would
        # land in memory as a blank user turn after the call's result.
        prompt = None
    return stream_run(agent.run_stream_events(prompt, message_history=history, deferred_tool_results=results))


agent_runner = AgentRunner(Agent, _run_agent, attachment_kinds=frozenset({"image", "audio", "video", "document"}))


def build_adapter(registration: AgentRegistration) -> PydanticFunctionAdapter:
    """The hook ``rb2.core.registration`` resolves for ``framework="pydantic_ai"``."""
    return PydanticFunctionAdapter(fn=registration.fn, sdk=registration.name)


def build_pydantic_adapter(model: str) -> PydanticAgentAdapter:
    """The demo agent (same shape as the history runner's: weather tool + concise prompt)."""
    from rb2.adapter.demo import SYSTEM_PROMPT, get_weather

    agent = Agent(model, instructions=SYSTEM_PROMPT)
    agent.tool_plain(get_weather)
    return PydanticAgentAdapter(agent=agent)
