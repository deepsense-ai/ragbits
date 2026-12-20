"""Ragbits v1 → AG-UI: event translation + the serving orchestration for this framework.

Everything ragbits-v1-specific about serving lives here, behind the SDK-agnostic
``rb2.core.adapter.AgentAdapter`` contract:

- **memory in**: the conversation's journal materializes to a v1 ``ChatFormat`` (a plain
  ``list[dict]`` of OpenAI-shaped messages); it becomes the agent's ``history``.
- **events out**: ``RagbitsAguiMapper`` translates the items ``Agent.run_streaming()`` yields;
  this adapter owns the ``RUN_STARTED``/``RUN_FINISHED`` envelope around them.
- **memory out**: the run's final ``AgentResultStreaming.history`` — which v1 assembles from the
  prompt, every tool-use message, and the assistant's reply — is the conversation's new memory.
- **usage out**: v1 reports one ``UsageItem`` per model call, which is already the ``llm_calls``
  shape (see ``usage.py``), plus a ``ragbits.usage`` CUSTOM event for the UI.

Two shapes are supported, mirroring the other adapters:

- ``RagbitsAgentAdapter`` — bring your own v1 ``Agent``, registered via ``app.add_adapter(adapter)``.
- ``RagbitsFunctionAdapter`` — bring a function registered with
  ``@app.agent(framework="ragbits")`` that runs the agent itself and yields the native items.

**Why the class adapter takes a factory, not an ``Agent``.** A v1 ``Agent`` is not turn-safe: with
``keep_history=True`` the run writes the finished history back onto ``self.history``, and
``_get_prompt_with_history`` mutates a ``Prompt`` *instance* prompt in place
(``ragbits/agents/_main.py``). One shared instance serving concurrent conversations would leak one
user's history into another's. So the adapter builds a fresh agent per turn and injects that turn's
history — and only then is ``keep_history=True`` safe to force, which it must be: for the
``prompt=SomePromptClass`` shape, v1 threads history into the prompt *only* when ``keep_history``
is set, so leaving it False would silently drop memory.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any, cast

from ag_ui.core import BaseEvent, RunStartedEvent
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
    drain_artifacts,
    journal_delta,
    last_user_message,
    reset_artifact_sink,
    sdk_version,
    set_artifact_sink,
    usage_event,
)

from ragbits.agents import Agent, AgentResultStreaming, AgentRunContext
from ragbits.core.prompt.prompt import Prompt

from .compaction import CompactionFailed, compact_history, compaction_calls, is_context_limit_error, trim_history
from .confirmations import (
    confirmations_from_resume,
    guard_repeated_calls,
    reset_pending_confirmations,
    run_context,
    run_finished,
    set_pending_confirmations,
    unanswered_user_text,
)
from .mapper import RagbitsAguiMapper
from .uploads import attachments_message
from .usage import llm_calls, turn_usage, usage_by_model

logger = logging.getLogger("serve")

#: Stamped onto every journal row this adapter writes — entries freeze the wire format of the SDK
#: version that produced them (the same rule the other adapters follow).
_SDK_VERSION = sdk_version("ragbits-agents", "ragbits")


_MEMORY_SDK = "ragbits"
#: Stamped onto every journal row this adapter writes.
_STAMP = MemoryStamp(sdk=_MEMORY_SDK, version=_SDK_VERSION)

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
#: not run (rate limit, provider outage). Distinct wording because the advice differs — the history
#: was NOT compacted, so "send it again" would fail identically.
_COMPACTION_UNAVAILABLE = (
    "The conversation grew past the model's context window, and it could not be summarized just now "
    "— please try again in a moment, or start a new conversation."
)


async def _compacted(ctx: TurnContext, history: list[dict], llm: Any) -> list[dict] | None:
    """The compacted history, billing the summarizer — or ``None`` when compaction itself failed.

    The rescue runs from inside the ``except`` that caught the overflow, so an exception raised
    *here* would replace the original error and the user would be told about a rate limit or a
    provider outage instead of the one thing they can act on: the conversation is too long. The
    summarizer is a best-effort remedy, and a remedy that fails must not also destroy the diagnosis.

    **The summarizer is billed however this ends.** ``compact_history`` folds the history in windows,
    so a failure on the third window does not refund the first two; it raises
    :class:`CompactionFailed` carrying that spend, and it is recorded here exactly as a successful
    compaction's would be. ``llm_calls`` is the one usage channel the serve layer still writes on an
    error turn, which is what makes that possible. Only a failure with no completed window bills
    nothing — because nothing was spent.
    """
    try:
        shortened, summarizer_usage = await compact_history(history, llm)
    except CompactionFailed as failed:
        logger.exception("compaction failed (conversation=%s) — reporting the original overflow", ctx.conversation_id)
        ctx.llm_calls = ctx.llm_calls + compaction_calls(failed.usage)
        return None
    except Exception:
        # Raised outside the window loop (building the prompt, an unusable history) — nothing was
        # sent to the summarizer, so there is nothing to bill.
        logger.exception("compaction failed (conversation=%s) — reporting the original overflow", ctx.conversation_id)
        return None
    ctx.llm_calls = ctx.llm_calls + compaction_calls(summarizer_usage)
    return shortened


def _finalize(
    ctx: TurnContext, handle: AgentResultStreaming, mapper: RagbitsAguiMapper
) -> tuple[list[dict], bytes | None]:
    """Fold one drained run into the TurnContext outputs, and return its final history.

    A turn may span several runs — a function that fans out sequentially yields a handle per run —
    so ``llm_calls`` **accumulates** and the turn aggregate is recomputed from every row rather than
    from this handle alone; memory, provider and model are **last-wins**, because the final run is
    the one the conversation continues from.

    ``history`` is only assigned once a run yields its prompt-with-history, so a run that died early
    has none — the caller then has nothing to persist and the turn keeps its prior memory. That case
    is what the second element reports: the encoded history when there was one, ``None`` when there
    was not. Handed back rather than read off ``ctx.memory_outcome`` because that attribute is a
    union — three of its five variants carry no ``full`` at all, so reaching through it for one is
    exactly the invalid state the union exists to rule out.
    """
    history = without_instructions(list(getattr(handle, "history", None) or []))
    calls = llm_calls(getattr(handle, "usage", None))
    ctx.llm_calls = ctx.llm_calls + calls
    ctx.usage = turn_usage(ctx.llm_calls, mapper.tool_calls)
    if calls:
        ctx.provider = calls[-1]["provider"]
        ctx.model = calls[-1]["model"]
    if not history:
        return history, None
    full = json.dumps(history).encode()
    ctx.memory_outcome = AppCut(full=full, stamp=_STAMP)
    return history, full


def _bill_partial_run(ctx: TurnContext, handle: AgentResultStreaming | None, mapper: RagbitsAguiMapper) -> None:
    """Fold a dead run's usage into the turn's billing channels — memory is left alone.

    The failure-path half of :func:`_finalize`: a run that died mid-stream already spent tokens on
    every request it completed, and v1 accumulates them on the handle as it goes. ``handle`` is
    ``None`` when ``run_streaming`` itself raised, i.e. before any request was made.
    """
    calls = llm_calls(getattr(handle, "usage", None)) if handle is not None else []
    if calls:
        ctx.llm_calls = ctx.llm_calls + calls
        ctx.usage = turn_usage(ctx.llm_calls, mapper.tool_calls)


def without_instructions(history: list[dict]) -> list[dict]:
    """``history`` minus the agent's own system prompt — conversation only.

    A v1 agent rebuilds its instructions from its own config on every turn, so a stored copy is at
    best redundant and at worst compounding: ``_get_prompt_with_history`` *replaces* the system
    message for a ``str`` prompt (harmless), but ``_prepare_synthesized_prompt`` **prepends** it for
    a ``Prompt``-class prompt, so a stored copy means the next turn is handed two, then three, then
    four — growing forever and paid for on every request. v1's own client has the same rule for the
    same reason: the history it replays holds user/assistant turns only.

    Only *leading* system messages are dropped. One appearing mid-conversation was put there by the
    application, not by the agent's prompt, and is content.
    """
    start = 0
    while start < len(history) and history[start].get("role") == "system":
        start += 1
    return history[start:]


def _with_attachments(prior: list[dict], run_input: Any, *, resuming: bool = False) -> list[dict]:
    """``prior`` plus this turn's uploads as a trailing user message, if it carries any.

    The result is what the agent runs against **and** what the journal delta is cut from, so an
    uploaded file becomes part of the conversation the next turn continues from — the same
    treatment the OpenAI adapter gives it. The bytes ride the memory journal inline (a ``data:``
    URI) because that is what the model has to see on a later turn; the *event log* stores only the
    ``blob://`` ref the serve layer dehydrated.

    ``resuming`` makes the lookup walk back to the last *user* message instead of reading the tail:
    on a confirmation resume the interrupted turn stored no memory and the replay ends with v1's
    assistant summary, so the tail holds no attachment and the history holds none either — the
    approved rerun lost the file. See ``uploads._resumed_attachment_parts``.
    """
    message = attachments_message(run_input, resuming=resuming)
    return [*prior, message] if message else prior


def _discard_memory(ctx: TurnContext) -> None:
    """Drop the turn's memory outputs, keeping the conversation at its pre-turn history.

    Used when the turn ended awaiting approval. v1 appends a ``ToolCallResult`` of "⏳ Awaiting
    user confirmation" to the run's history; persisting that would tell the resume run the tool had
    already answered, so it would never re-issue the call (see ``confirmations``). Usage is
    deliberately left alone — the attempt cost real tokens.
    """
    ctx.memory_outcome = NoMemory(reason=NoMemoryReason.WITHHELD)


async def _drain(handle: AgentResultStreaming, mapper: RagbitsAguiMapper) -> AsyncIterator[BaseEvent]:
    """Map every item of one run to AG-UI, closing any block still open when it ends."""
    async for item in handle:
        for event in mapper.map(item):
            yield event
    for event in mapper.finish():
        yield event


def needs_structured_input(agent: Agent[Any, Any, Any]) -> bool:
    """Whether this agent's prompt requires a pydantic input model rather than a string.

    Mirrors v1's own branch in ``_prepare_synthesized_prompt``: a ``Prompt`` **class** (given either
    as ``prompt`` or as the ``prompt_cls`` an ``Agent`` subclass declares) is instantiated with the
    run's input, and ``Prompt.__init__`` rejects *any* string — regardless of whether the prompt
    declares an ``input_type``. So a chat message alone cannot drive this shape.
    """
    candidates = (getattr(agent, "prompt_cls", None), agent.prompt)
    return any(isinstance(c, type) and issubclass(c, Prompt) for c in candidates)


def prepare_agent(agent: Agent[Any, Any, Any], history: list[dict]) -> Agent[Any, Any, Any]:
    """Point a *freshly built* agent at one turn's stored history.

    ``history`` is conversation only — the agent supplies its own instructions (see
    :func:`without_instructions`).

    ``keep_history`` is forced on because it is what threads history into a ``Prompt``-class
    prompt, which v1 otherwise builds from the input alone. It is *not* what makes a ``str``-prompt
    agent remember — that shape reads ``self.history`` either way — and it is safe to force only
    because the agent is per-turn (see the module docstring).

    A ``Prompt`` **instance** prompt ignores ``history`` entirely in v1, so that shape cannot carry
    memory across turns — warn rather than let the conversation silently forget.
    """
    if isinstance(agent.prompt, Prompt):
        logger.warning(
            "ragbits agent %r uses a Prompt *instance* as its prompt; v1 builds that turn's messages "
            "from the instance alone, so stored history is not applied and the conversation will not "
            "remember earlier turns. Pass the Prompt class (or a str prompt) instead.",
            agent.name or type(agent).__name__,
        )
    guard_repeated_calls(agent)
    agent.history = list(history)
    agent.keep_history = True
    return agent


@dataclass
class RagbitsAgentAdapter:
    """Serves any user-supplied ragbits v1 ``Agent`` — the "bring your own agent" shape.

    Takes an ``agent_factory`` rather than an ``Agent``: see the module docstring for why one
    instance cannot be shared across turns.
    """

    agent_factory: Callable[[], Agent[Any, Any, Any]]
    # Turns the message text into the agent's prompt input. Required for a ``Prompt``-class agent,
    # which cannot take a string (see :func:`needs_structured_input`); ``None`` passes the text
    # through, which is what a ``str``-prompt agent wants.
    input_factory: Callable[[str], Any] | None = None
    # Reactive context-window rescue: when the run is rejected as too long, fold the
    # old history into a summary and retry the run once. The summary is a model call; it uses the
    # agent's own LLM.
    autocompact: bool = True

    framework = "ragbits"
    sdk: str = "ragbits"
    single_use_resumes = True
    # v1 content parts exist for images and documents only (uploads.content_parts).
    attachment_kinds = frozenset({"image", "document"})

    def stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        return self._stream(ctx)

    def _run_argument(self, agent: Agent[Any, Any, Any], text: str | None) -> Any:
        """The turn's input in the shape this agent's prompt accepts.

        A ``Prompt``-class agent takes a pydantic model, and there is no way to guess which fields
        a chat message maps onto — so refuse with the two fixes named, rather than let v1's
        ``ValueError("Input data must be of pydantic model type")`` surface mid-turn with no clue
        about what to do.
        """
        if self.input_factory is not None:
            return self.input_factory(text or "")
        if needs_structured_input(agent):
            raise TypeError(
                f"ragbits agent {agent.name or type(agent).__name__!r} uses a Prompt class, which takes a "
                "pydantic input model rather than the message text. Pass input_factory= to "
                "RagbitsAgentAdapter (e.g. input_factory=lambda text: MyInput(question=text)), or serve it "
                "with @app.agent(framework='ragbits') and build the input inside your function."
            )
        return text

    async def _stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        run_input = ctx.run_input
        yield RunStartedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id)

        # Server-side agent memory is the sole continuation source and is deliberately NOT derived
        # from the AG-UI event log (*Agent memory* in `core/CONTEXT.md`); only the turn's newest user
        # message comes off the run input, the rest of run_input.messages being the frontend
        # replaying history the stored ChatFormat already holds.
        prior: list[dict] = json.loads(ctx.memory) if ctx.memory else []
        user = last_user_message(run_input)
        # A resume run answers the previous turn's confirmation. That turn stored no memory, so its
        # question is not in ``prior`` — it survives only in the frontend's replayed messages.
        approvals = confirmations_from_resume(run_input)
        # Normalised to "" like the function and chat paths: a `None` reaching a `str`-prompt
        # agent makes v1 substitute the *system prompt* as the user message.
        text = user[1] if user else (unanswered_user_text(run_input) if approvals else "")

        # Uploads ride the history as their own user message: v1's run_streaming takes a str and
        # nothing else, so they cannot ride the input (see ``uploads``). The stored history is
        # conversation only; the agent supplies its own instructions.
        # prepare_agent() receives the uploads through the SDK history.
        base = _with_attachments(without_instructions(prior), run_input, resuming=bool(approvals))
        mapper = RagbitsAguiMapper()
        token = set_artifact_sink(ArtifactSink())
        approvals_token = set_pending_confirmations(approvals)
        compacted = False
        streamed_content = False
        try:
            while True:
                agent = prepare_agent(self.agent_factory(), base)
                run_arg = self._run_argument(agent, text)
                handle = None
                try:
                    handle = agent.run_streaming(run_arg, context=AgentRunContext(tool_confirmations=approvals))
                    async for event in _drain(handle, mapper):
                        streamed_content = True
                        yield event
                    break
                except (asyncio.CancelledError, GeneratorExit):
                    # The consumer stopped the turn. The reply is not stored, but the
                    # user's message was delivered and replays, so the next turn must see it —
                    # same as the ChatInterface path's ``_remember_interrupted``.
                    _bill_partial_run(ctx, handle, mapper)
                    if text and not approvals:
                        interrupted = [*base, {"role": "user", "content": text}]
                        kind, payload = journal_delta(prior, interrupted)
                        full = json.dumps(interrupted).encode()
                        if kind == "entry":
                            ctx.memory_outcome = AdapterCut(full=full, entries=(payload,), stamp=_STAMP)
                        else:
                            ctx.memory_outcome = Rewritten(full=full, stamp=_STAMP)
                    raise
                except Exception as exc:
                    # Whatever happens next — re-raise, or compact and retry — the dead run's
                    # model spend is real and `llm_calls` is the one usage channel the serve
                    # layer still writes on an error turn. Harvest it now, exactly as the
                    # compaction path bills its own partial spend on failure; a retry's
                    # `_finalize` accumulates on top rather than overwriting.
                    _bill_partial_run(ctx, handle, mapper)
                    if not self.autocompact or compacted or not is_context_limit_error(exc):
                        raise
                    compacted = True
                    logger.info("context window exceeded (conversation=%s) — compacting", ctx.conversation_id)
                    shortened = await _compacted(ctx, base, agent.llm)
                    if shortened is None:
                        # The summarizer itself failed; the conversation is still too long and that
                        # is the only thing the user can act on. `_compacted` logged the cause.
                        raise ContextWindowExceededError(_COMPACTION_UNAVAILABLE) from exc
                    if shortened is base:
                        # Nothing before the recent tail to fold: the overflow *is* the tail — one
                        # pasted document, one inline image. Retrying would re-send a byte-identical
                        # request to the model that just refused it, so fail here instead of buying
                        # a second guaranteed rejection, and say what would actually help.
                        logger.warning(
                            "context window exceeded but the history cannot be compacted "
                            "(conversation=%s) — the latest message overflows on its own",
                            ctx.conversation_id,
                        )
                        raise ContextWindowExceededError(_TOO_LARGE_TO_COMPACT) from exc
                    base = shortened
                    if streamed_content:
                        # Part of the reply already reached the user; re-running would duplicate it.
                        # Persist the shortened history anyway (the app stores memory even for
                        # error turns) so the user's next message fits.
                        ctx.memory_outcome = Rewritten(  # history rewritten
                            full=json.dumps(base).encode(), stamp=_STAMP
                        )
                        raise ContextWindowExceededError(_COMPACTED_MID_REPLY) from exc
                    mapper = RagbitsAguiMapper()  # a fresh run must not inherit the dead one's state

            # `full is None` is exactly "this run yielded no history" — the condition the branches
            # below used to spell as `history`, kept in the one value that also carries the payload.
            history, full = _finalize(ctx, handle, mapper)
            if mapper.confirmations:
                _discard_memory(ctx)
            elif compacted and full is not None:
                # Compaction rewrote history, so the stored journal rows no longer prefix it.
                ctx.memory_outcome = Rewritten(full=full, stamp=_STAMP)
            elif full is not None:
                # Delta against the ORIGINAL loaded history so the turn's user message rides the
                # entry. A prompt rewrite (v1 replaces the system message in place) diverges the
                # prefix and degrades to a checkpoint — still correct, just larger.
                kind, payload = journal_delta(prior, history)
                if kind == "entry":
                    ctx.memory_outcome = AdapterCut(full=full, entries=(payload,), stamp=_STAMP)
                else:
                    ctx.memory_outcome = Rewritten(full=full, stamp=_STAMP)
            yield usage_event(usage_by_model(ctx.llm_calls))
            # Files a tool produced via rb2.emit_artifact ride out just before RUN_FINISHED.
            async for event in drain_artifacts(ctx):
                yield event
        finally:
            reset_pending_confirmations(approvals_token)
            reset_artifact_sink(token)
        yield run_finished(run_input, mapper.confirmations, mapper.confirmation_calls)


@dataclass
class RagbitsFunctionAdapter(FunctionAdapter):
    """Serves a function registered with ``@app.agent(framework="ragbits")``.

    The function declares the inputs it needs from ``app.agent`` — with
    ``agent_history`` already decoded to a v1 ``ChatFormat`` list — builds and runs its agent
    however it likes, and yields the native items ``Agent.run_streaming()`` produces. Return
    ``stream_run(agent.run_streaming(...))`` to include the final ``AgentResultStreaming`` handle
    automatically. When streaming manually, yield that handle last for memory and usage.

    The function is responsible for passing ``agent_history`` into its agent — see
    :func:`prepare_agent`, which the examples call.
    """

    # The registration name: what the conversation pins to and what usage rows are tagged with.
    framework = "ragbits"
    sdk: str = "ragbits"
    single_use_resumes = True
    # Context-window rescue. A consumer function cannot be safely re-run — its side
    # effects already happened — so the rescue is memory-only: shorten the STORED history so the
    # user's next message fits, and fail this turn readably. The function owns its model, so this
    # adapter has no LLM to summarize with unless one is supplied; without it the fallback is
    # ``trim_history``, which is lossier but needs nothing.
    autocompact: bool = True
    compaction_llm: Any = None

    # The function shape journals too, but the delta cut happens in the serve layer (a prefix check
    # of the full state against the loaded memory): consumer code may have edited the history it was
    # handed, and only the serve layer sees both states at persist time. So this adapter fills only
    # AppCut, never cutting a delta itself.

    def stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        return self._stream(ctx)

    async def _stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        run_input = ctx.run_input
        yield RunStartedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id)

        prior: list[dict] = json.loads(ctx.memory) if ctx.memory else []
        user = last_user_message(run_input)
        # On a confirmation resume the previous turn stored no memory, so its question survives only
        # in the replayed messages — hand it back as this run's input, because that is what it is.
        approvals = confirmations_from_resume(run_input)
        text = user[1] if user else (unanswered_user_text(run_input) if approvals else "")

        # prepare_agent() receives the uploads through the SDK history.
        base = _with_attachments(without_instructions(prior), run_input, resuming=bool(approvals))

        mapper = RagbitsAguiMapper()
        handles = 0
        token = set_artifact_sink(ArtifactSink())
        # The function builds its own agent, so the approvals reach it through run_context().
        approvals_token = set_pending_confirmations(approvals)
        try:
            try:
                async with self.agent_stream(ctx, agent_history=base, user_input=text) as native_items:
                    async for item in native_items:
                        # The function terminates by yielding its AgentResultStreaming handle; harvest
                        # it (it is not displayable content) and map everything else. A function that
                        # runs several agents in sequence yields one handle per run, so each is folded
                        # in as it arrives — usage accumulates, memory is last-wins.
                        if isinstance(item, AgentResultStreaming):
                            handles += 1
                            _finalize(ctx, item, mapper)
                            continue
                        for event in mapper.map(item):
                            yield event
            except Exception as exc:
                if not self.autocompact or not is_context_limit_error(exc):
                    raise
                # Memory-only rescue: the function's side effects already happened, so it cannot be
                # re-run. Shorten the stored history so the user's NEXT message fits, and fail this
                # turn readably.
                logger.info("context window exceeded (conversation=%s) — compacting", ctx.conversation_id)
                if self.compaction_llm is not None:
                    shortened = await _compacted(ctx, base, self.compaction_llm)
                    if shortened is None:
                        raise ContextWindowExceededError(_COMPACTION_UNAVAILABLE) from exc
                else:
                    logger.info(
                        "no compaction_llm configured for %r — trimming the history instead of "
                        "summarizing it (set RagbitsFunctionAdapter.compaction_llm to summarize)",
                        self.sdk,
                    )
                    shortened = trim_history(base)
                if shortened is base:
                    # Neither rescue could shorten it — see the class adapter above. Rewriting the
                    # memory to itself would leave every later turn failing identically with no
                    # signal, so leave it untouched and say what would actually help.
                    logger.warning(
                        "context window exceeded but the history cannot be shortened "
                        "(conversation=%s) — the latest message overflows on its own",
                        ctx.conversation_id,
                    )
                    raise ContextWindowExceededError(_TOO_LARGE_TO_COMPACT) from exc
                ctx.memory_outcome = AppCut(full=json.dumps(shortened).encode(), stamp=_STAMP)
                raise ContextWindowExceededError(_COMPACTED_MID_REPLY) from exc
            for event in mapper.finish():
                yield event

            # One branch, because both arms decide the turn's MemoryOutcome and the last writer would
            # win: a confirmation turn that also lost its handle has nothing to withhold, so
            # NOT_HARVESTED is the honest answer for it and _discard_memory must not run.
            if handles:
                if mapper.confirmations:
                    # The turn is awaiting approval — its history holds v1's "⏳ Awaiting user
                    # confirmation" placeholder, which must not become the conversation's memory.
                    _discard_memory(ctx)
                yield usage_event(usage_by_model(ctx.llm_calls))
            else:
                # Without the handle there is no memory or usage to harvest: the reply reached the
                # user but this exchange is absent from the next turn's history, so the conversation
                # silently "forgets" it. Loud, because the symptom surfaces far from the cause.
                logger.warning(
                    "ragbits function agent %r finished without yielding its AgentResultStreaming "
                    "handle (conversation=%s) — the turn's memory and usage are lost; the function "
                    "must terminate by yielding the run handle.",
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
            reset_pending_confirmations(approvals_token)
        yield run_finished(run_input, mapper.confirmations, mapper.confirmation_calls)


async def stream_run(run: AgentResultStreaming) -> AsyncGenerator[Any, None]:
    """Return ``stream_run(agent.run_streaming(...))`` from a regular agent function.

    Forward the native items, then supply the completed handle for memory and usage.
    """
    async for item in run:
        yield item
    yield run


def _validate_prompt(agent: Agent) -> None:
    if isinstance(agent.prompt, Prompt):
        raise TypeError(
            "A v1 Prompt instance ignores conversation history. Use a string prompt or a Prompt class with @app.agent."
        )
    if needs_structured_input(agent):
        raise TypeError("This v1 Prompt class needs structured input. Use @app.agent to build its input model.")


def _run_agent(agent: Agent, text: str, history: list[dict], _context: UserContext) -> AsyncIterator[Any]:
    return stream_run(prepare_agent(agent, history).run_streaming(text, context=run_context()))


# The adapter feeds v1 image and document parts only. A function registered with app.agent declares
# nothing: it may read other kinds off user_context.attachments itself.
agent_runner = AgentRunner(
    Agent,
    _run_agent,
    factory_required=True,
    validate=_validate_prompt,
    attachment_kinds=frozenset({"image", "document"}),
)


def build_adapter(registration: AgentRegistration) -> RagbitsFunctionAdapter:
    """The hook ``rb2.core.registration`` resolves for ``framework="ragbits"``."""
    return RagbitsFunctionAdapter(fn=registration.fn, sdk=registration.name)


def build_ragbits_adapter(model: str) -> RagbitsAgentAdapter:
    """The demo agent (weather tool + the concise prompt every SDK's demo shares), built per turn.

    To serve your own agent, construct ``RagbitsAgentAdapter(agent_factory=...)`` directly with a
    factory that returns a **new** ``Agent`` each call — see the module docstring.
    """

    def factory() -> Agent[Any, Any, Any]:
        from rb2.adapter.demo import SYSTEM_PROMPT, get_weather

        from ragbits.core.llms import LiteLLM

        # v1 annotates __new__ with the lazy-loading mixin, not the concrete subclass.
        llm = cast(LiteLLM, LiteLLM(model))
        return Agent(llm=llm, prompt=SYSTEM_PROMPT, tools=[get_weather])

    return RagbitsAgentAdapter(agent_factory=factory)
