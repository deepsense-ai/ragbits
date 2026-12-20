"""OpenAI Agents SDK → AG-UI: the hand-written mapper + journal memory, in two serving shapes.

Continuation is provider-agnostic input-list replay (the same mechanism the history runner uses):
the prior turn's input-item list is materialized from the conversation's memory journal, fed back
into the run, and the turn's delta (``journal_delta`` against ``result.to_input_list()``) is
appended as a journal entry — a checkpoint when compaction rewrote the history. So this SDK uses
the journal path (like Pydantic AI), not the native session store (like Claude) — it leaves
``memory_policy`` at the default ``JOURNALLED`` and ignores ``ctx.session_id``.

Lifecycle events (RUN_STARTED/RUN_FINISHED) are emitted here because, like the Claude adapter, the
mapper only covers message content — the OpenAI Agents SDK has no native AG-UI machinery. The SDK
never echoes the user prompt back, so the app-side event log gets the user message from the run
input, not from this stream.

Two shapes are supported, mirroring the Pydantic adapter:

- ``OpenAIAgentAdapter`` — bring your own ``agents.Agent`` object (or none for the demo agent); the
  adapter drives ``Runner.run_streamed`` itself.
- ``OpenAIFunctionAdapter`` — bring a function (registered via ``app.agent``) that
  runs the agent itself and yields the *native* ``stream_events()`` objects, terminated by yielding
  the ``RunResultStreaming`` handle so this adapter can harvest memory/usage from it.

Both share ``_finalize``: the SDK's native stream carries no result-bearing terminal event (unlike
Pydantic's ``AgentRunResultEvent``), so memory/usage are read off the ``RunResultStreaming`` handle
after the event stream drains.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from typing import Any, cast, overload

from ag_ui.core import BaseEvent, RunAgentInput, RunFinishedEvent, RunStartedEvent
from agents import Agent, Runner, RunResultStreaming, TResponseInputItem

# Shared with the history runner on purpose: agent shape and per-(turn, model) usage normalisation
# (OpenAI's cache-token billing semantics) must not fork.
from rb2.adapter import (
    AdapterCut,
    AgentRegistration,
    AgentRunner,
    AppCut,
    ArtifactSink,
    ContextWindowExceededError,
    FunctionAdapter,
    MemoryStamp,
    NoMemory,
    NoMemoryReason,
    Rewritten,
    TurnContext,
    UserContext,
    attachment_parts,
    drain_artifacts,
    journal_delta,
    last_user_message,
    reset_artifact_sink,
    sdk_version,
    set_artifact_sink,
    usage_by_model_from_calls,
    usage_event,
)

from .compaction import compact_input_items, is_context_limit_error
from .mapper import OpenAIAguiMapper
from .runner import _build_agent, _llm_calls, _usage_dict
from .streaming import run_events, stream_run

logger = logging.getLogger("serve")

_COMPACTED_MID_REPLY = (
    "The conversation grew past the model's context window mid-reply. Its history has been "
    "compacted to fit — please send your message again."
)

# Stamped onto every journal row this adapter writes: entries freeze the wire format of the SDK
# version that produced them (same rule as messages.sdk_version on the runner path).
_SDK_VERSION = sdk_version("openai-agents")

#: Stamped onto every journal row this adapter writes.
_STAMP = MemoryStamp(sdk="openai_agents", version=_SDK_VERSION)


def _data_uri(source: Any) -> str:
    """An ``InputContentDataSource`` as a ``data:`` URI (values may be raw base64 or already a URI)."""
    value = source.value
    if value.startswith("data:"):
        return value
    return f"data:{source.mime_type or 'application/octet-stream'};base64,{value}"


def _user_content(run_input: RunAgentInput, text: str) -> str | list[dict[str, Any]]:
    """Build the OpenAI Responses user content from the trailing message.

    Plain ``text`` when there are no uploads; otherwise an ``input_text`` part (omitted when ``text``
    is empty, since the composer allows upload-only turns and the API rejects an empty text part)
    plus one part per uploaded file (``input_image`` / ``input_file``). Audio/video parts are dropped
    with a warning — the Responses input has no equivalent. Uploads ride the trailing user message.
    """
    return _content(text, attachment_parts(run_input))


@overload
def build_input(text: str, user_context: UserContext, *, agent_history: None = None) -> str | list[dict[str, Any]]: ...


@overload
def build_input(
    text: str, user_context: UserContext, *, agent_history: Sequence[TResponseInputItem]
) -> list[TResponseInputItem]: ...


def build_input(
    text: str, user_context: UserContext, *, agent_history: Sequence[TResponseInputItem] | None = None
) -> str | list[dict[str, Any]] | list[TResponseInputItem]:
    """Build the new user content, or the complete input list when given ``agent_history``.

    An empty history starts a new list. A resume with no new content just copies the history.
    """
    if any(part.type not in ("image", "document") for part in user_context.attachments):
        raise ValueError("OpenAI input supports images and documents only")
    content = _content(text, user_context.attachments)
    if agent_history is None:
        return content
    items = list(agent_history)
    if content:
        items.append(cast(TResponseInputItem, {"role": "user", "content": content}))
    return items


def _content(text: str, parts: Sequence[Any]) -> str | list[dict[str, Any]]:
    if not parts:
        return text
    content: list[dict[str, Any]] = [{"type": "input_text", "text": text}] if text.strip() else []
    for part in parts:
        source = part.source
        if source.type not in ("data", "url"):
            raise ValueError("Attachments require inline data or a URL")
        if part.type == "image":
            image_url = _data_uri(source) if source.type == "data" else source.value
            content.append({"type": "input_image", "image_url": image_url})
        elif part.type == "document":
            if source.type == "data":
                content.append({"type": "input_file", "filename": _filename(part), "file_data": _data_uri(source)})
            else:
                content.append({"type": "input_file", "file_url": source.value})
        else:
            logger.warning("dropping unsupported OpenAI input part of type %r", part.type)
    return content


def _filename(part: Any) -> str:
    metadata = getattr(part, "metadata", None)
    if isinstance(metadata, dict) and (metadata.get("name") or metadata.get("filename")):
        return str(metadata.get("name") or metadata.get("filename"))
    return "upload"


def _finalize(
    ctx: TurnContext,
    result: RunResultStreaming,
    mapper: OpenAIAguiMapper,
    fallback_model: str | None = None,
) -> tuple[list[Any], bytes]:
    """Fill the TurnContext outputs (memory, usage, llm_calls) from a drained streaming run.

    Read off the ``RunResultStreaming`` handle after ``stream_events()`` is exhausted, since the
    OpenAI SDK's native stream has no result-carrying terminal event.

    Returns the turn's final input-item list and its encoded form — the same pair that went into the
    ``AppCut``. Handed back rather than read off ``ctx.memory_outcome`` because that attribute is a
    union: three of its five variants carry no ``full`` at all, so reaching through it for one is
    exactly the invalid state the union exists to rule out.
    """
    # `full` is the whole input-item list — the in-RAM round-trip the SDK's whole-in/whole-out API
    # imposes. Only the turn's DELTA is persisted (journal_delta cuts it: the class adapter below,
    # or the serve layer for the function shape); the full state is also the head-race checkpoint
    # source in _persist_journal_memory, which is why every journalled variant carries it.
    items = result.to_input_list()
    full = json.dumps(items).encode()
    ctx.memory_outcome = AppCut(full=full, stamp=_STAMP)
    ctx.provider = "openai"
    ctx.model = mapper.last_model or fallback_model
    # A handoff run bills several models across several responses, but _llm_calls stamps the one model
    # it is passed onto every raw_responses row. Re-attribute each row to the model that actually
    # served its response (sniffed per response.created/completed by the mapper), so a gpt-4o-mini
    # triage → gpt-4o specialist handoff does not charge the mini's tokens to the specialist.
    # ctx.model is the fallback for any response the mapper never saw a model for.
    ctx.llm_calls = _llm_calls(result, ctx.model)
    for call in ctx.llm_calls:
        model = mapper.models_by_response.get(call.get("provider_response_id"))
        if model:
            call["model"] = model
    usage = _usage_dict(result.context_wrapper.usage)
    usage["tool_calls"] = mapper.tool_calls
    ctx.usage = usage
    return items, full


@dataclass
class OpenAIAgentAdapter:
    model: str
    # Bring-your-own agent (like PydanticAgentAdapter.agent). None => the weather demo agent built
    # per run from ``model``. A supplied agent already carries its own model, so ``model`` then only
    # tags usage rows until ``mapper.last_model`` overrides it.
    agent: Agent | None = None
    # Reactive context-window rescue: when the provider rejects the run as too long,
    # compact the item list via the Responses API's native compaction and retry the run once.
    autocompact: bool = True

    framework = "openai_agents"
    sdk: str = "openai_agents"
    # memory_policy stays JOURNALLED: agent memory is an opaque input-item list, not a native session.
    # The Responses input has image and file parts only (_content).
    attachment_kinds = frozenset({"image", "document"})

    def stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        return self._stream(ctx)

    async def _stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        run_input = ctx.run_input
        yield RunStartedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id)

        # Server-side agent memory (the stored input-item list) is the sole continuation source, and
        # it is deliberately NOT derived from the AG-UI event log (*Agent memory* in `core/CONTEXT.md`): when
        # there is no stored memory the agent starts fresh, exactly like the Pydantic adapter. Only
        # the turn's newest user message is taken from the run input — the rest of run_input.messages
        # is the frontend replaying history the prior items already hold.
        prior: list = json.loads(ctx.memory) if ctx.memory else []
        user = last_user_message(run_input)
        # No NEW user message (last_user_message is trailing-only, and never fires on a resume:
        # both replay old, already-answered messages the prior items already hold) => send
        # just the prior items. Appending an old message again — or a fabricated {"role": "user",
        # "content": ""} — would be replayed to the model *and* persisted into the memory journal by
        # result.to_input_list(), so the duplicate would haunt every later turn.
        # Uploaded files ride the trailing user message as native multimodal content.
        input_items = [*prior, {"role": "user", "content": _user_content(run_input, user[1])}] if user else list(prior)

        mapper = OpenAIAguiMapper()
        agent = self.agent if self.agent is not None else _build_agent(self.model)
        token = set_artifact_sink(ArtifactSink())
        compacted = False
        streamed_content = False
        try:
            while True:
                try:
                    result = Runner.run_streamed(agent, input_items)
                    async with run_events(result) as events:
                        async for event in events:
                            for agui_event in mapper.map(event):
                                streamed_content = True
                                yield agui_event
                    break
                except Exception as exc:
                    if not self.autocompact or compacted or not is_context_limit_error(exc):
                        raise
                    # Reactive rescue: the provider rejected the run as too long.
                    # Compact once via the Responses API's native compaction and retry. Compaction
                    # uses self.model (the run may have died before the mapper sniffed one).
                    compacted = True
                    logger.info("context window exceeded (conversation=%s) — compacting", ctx.conversation_id)
                    input_items = await compact_input_items(input_items, self.model)
                    if streamed_content:
                        # Part of the reply already reached the user; re-running would duplicate
                        # it. Persist the compacted memory (the app stores memory even for
                        # error turns) so the next message fits, and fail this turn readably.
                        ctx.memory_outcome = Rewritten(  # history rewritten
                            full=json.dumps(input_items).encode(), stamp=_STAMP
                        )
                        raise ContextWindowExceededError(_COMPACTED_MID_REPLY) from exc
                    mapper = OpenAIAguiMapper()  # a fresh run must not dedup against the dead one

            items, full = _finalize(ctx, result, mapper, fallback_model=self.model)
            # Delta vs the ORIGINAL loaded prior (not input_items) so the turn's user message
            # rides the entry; a compaction this turn diverges the prefix -> checkpoint.
            kind, payload = journal_delta(prior, items)
            if kind == "entry":
                ctx.memory_outcome = AdapterCut(full=full, entries=(payload,), stamp=_STAMP)
            else:
                ctx.memory_outcome = Rewritten(full=full, stamp=_STAMP)
                if not compacted:
                    # Tripwire: outside compaction the prior items must prefix to_input_list().
                    # Firing means the SDK started rewriting echoed items (normalizing fields,
                    # reordering, a handoff input filter) — every turn then silently degrades to
                    # a full checkpoint and the journal's write savings evaporate. Still correct,
                    # but worth knowing the day it starts, not when the disk bill arrives.
                    logger.warning(
                        "journal delta degraded to a checkpoint outside compaction (conversation=%s)",
                        ctx.conversation_id,
                    )

            # No total_cost_usd: unlike Claude's ResultMessage, the OpenAI SDK result exposes no
            # aggregate cost figure — cost is left to usage_by_model_from_calls' per-model attribution.
            yield usage_event(usage_by_model_from_calls(ctx.llm_calls))
            # Files a tool produced via rb2.emit_artifact, just before RUN_FINISHED.
            async for event in drain_artifacts(ctx):
                yield event
        finally:
            reset_artifact_sink(token)
        yield RunFinishedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id)


@dataclass
class OpenAIFunctionAdapter(FunctionAdapter):
    """Serves a function registered with ``app.agent`` (framework="openai_agents").

    The function declares the inputs it needs from ``app.agent`` — with
    ``agent_history`` already decoded to the SDK's native input-item list — runs its agent however it
    likes, and yields the *native* objects ``Runner.run_streamed(...).stream_events()`` produces. It
    can return ``stream_run(Runner.run_streamed(...))`` to include the final ``RunResultStreaming``
    handle automatically. When streaming manually, yield that handle last so the adapter can
    record memory and usage.
    """

    # The registration name: what the conversation pins to and what usage rows are tagged with.
    framework = "openai_agents"
    sdk: str = "openai_agents"

    # The function shape journals too — but the delta cut happens in the serve layer (a prefix
    # check of the full state against the loaded memory), because consumer code may have edited the
    # history it was handed and only the serve layer sees both states at persist time. Hence this
    # adapter answers with AppCut and never cuts a delta itself.

    def stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        return self._stream(ctx)

    async def _stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        run_input = ctx.run_input
        yield RunStartedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id)

        # agent_history is this SDK's native memory: the stored input-item list, sole continuation
        # source (never derived from the AG-UI event log — *Agent memory* in `core/CONTEXT.md`). The
        # function decides how to feed it to the runner; the adapter just decodes and hands it over.
        prior: list = json.loads(ctx.memory) if ctx.memory else []

        mapper = OpenAIAguiMapper()
        result: RunResultStreaming | None = None
        token = set_artifact_sink(ArtifactSink())
        try:
            try:
                async with self.agent_stream(ctx, agent_history=prior) as native_events:
                    async for event in native_events:
                        # The function terminates by yielding its RunResultStreaming handle; capture it
                        # (it is not displayable content) and map everything else through the mapper.
                        if isinstance(event, RunResultStreaming):
                            result = event
                            continue
                        for agui_event in mapper.map(event):
                            yield agui_event
            except Exception as exc:
                # A consumer function cannot be safely re-run (its side effects already happened),
                # so the rescue here is memory-only: compact the stored history so the user's NEXT
                # message fits, and fail this turn readably. Compaction needs a model name; the
                # stored items carry none, so it is sniffed off the stream — a pre-first-response
                # failure (nothing sniffed) falls through to the generic error path.
                if not is_context_limit_error(exc) or not mapper.last_model:
                    raise
                logger.info("context window exceeded (conversation=%s) — compacting", ctx.conversation_id)
                compacted_items = await compact_input_items(prior, mapper.last_model)
                ctx.memory_outcome = AppCut(full=json.dumps(compacted_items).encode(), stamp=_STAMP)
                raise ContextWindowExceededError(_COMPACTED_MID_REPLY) from exc

            if result is not None:
                # No fallback model: a registered function owns its agent's model, so
                # mapper.last_model (sniffed off the stream) is the only source — parity with how the
                # Pydantic function adapter reads the model off the run result, not the config.
                _finalize(ctx, result, mapper)
                yield usage_event(usage_by_model_from_calls(ctx.llm_calls))
            else:
                # The function drained without yielding its RunResultStreaming handle (the documented
                # contract). Without it there is no memory/usage to harvest: the reply reached the user
                # but this exchange is absent from the next turn's history, so the conversation silently
                # "forgets" it. Loud warning — the symptom (amnesia) otherwise surfaces far from here.
                logger.warning(
                    "OpenAI function agent %r finished without yielding its RunResultStreaming handle "
                    "(conversation=%s) — the turn's memory and usage are lost; the function must "
                    "terminate by yielding the run result.",
                    self.sdk,
                    ctx.conversation_id,
                )
                # Recorded, not merely absent: NOT_HARVESTED is what lets a reader tell a lost turn
                # from one that legitimately had nothing to store.
                ctx.memory_outcome = NoMemory(reason=NoMemoryReason.NOT_HARVESTED)
            async for event in drain_artifacts(ctx):
                yield event
        finally:
            reset_artifact_sink(token)
        yield RunFinishedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id)


def _run_agent(agent: Agent, text: str, history: list[TResponseInputItem], context: UserContext) -> AsyncIterator[Any]:
    items = build_input(text, context, agent_history=history)
    return stream_run(Runner.run_streamed(agent, items))


# build_input refuses audio and video, so add_agent() agents declare what it takes. A function
# registered with app.agent declares nothing: it reads user_context.attachments itself.
agent_runner = AgentRunner(Agent, _run_agent, attachment_kinds=frozenset({"image", "document"}))


def build_adapter(registration: AgentRegistration) -> OpenAIFunctionAdapter:
    """The hook ``rb2.core.registration`` resolves for ``framework="openai_agents"``."""
    return OpenAIFunctionAdapter(fn=registration.fn, sdk=registration.name)


def build_openai_adapter(model: str, agent: Agent | None = None) -> OpenAIAgentAdapter:
    """Construct the class adapter for ``model``. With ``agent=None`` the demo agent (weather tool +
    concise prompt, same shape as the history runner's) is built per run in ``_stream`` via
    ``_build_agent``; pass an ``agents.Agent`` to serve your own (the "bring your own agent" flow)."""
    return OpenAIAgentAdapter(model=model, agent=agent)
