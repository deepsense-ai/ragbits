"""Context management for a pydantic-ai agent served by ragbits (ADR 0157).

Modelled on Codex and Claude Code: the history stays whole until it reaches a token budget, then
it is compacted, cheap tiers first, to well below the budget. Large tool output spills to the app's
cache and the model reads it back. The summary is prepared in the background after each turn, so
reaching the budget usually costs no model call.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from ag_ui.core import CustomEvent
from opentelemetry.trace import Tracer
from pydantic_ai import CapabilityEvent, ModelRequestContext, RunContext
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse
from pydantic_ai.models import Model, ModelRequestParameters
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.settings import ModelSettings
from pydantic_ai.tools import ToolSelector
from pydantic_ai_harness.compaction import (
    ClampOversizedMessages,
    ClearToolResults,
    CompactionStrategy,
    FallbackCompaction,
    SlidingWindowCompaction,
    SummarizingCompaction,
    TieredCompaction,
    compact_now,
    estimate_context_tokens,
    estimate_token_count,
)
from pydantic_ai_harness.tool_output_limits import Band, Spill, ToolOutputLimits, Truncate
from rb2.core.adapter import ContextWindowExceededError, TurnContext
from rb2.core.events import compaction_event, compaction_started_event, context_usage_event

from ..runner import _compaction_llm_calls
from .budget import ContextBudget, ContextSettings
from .cache import CacheOverflowStore, TtlCache, conversation_key
from .summary import PreparedSummary, PreparedSummaryTier, PriorTurns, SummaryStore, message_mark, summary_of

logger = logging.getLogger("serve")

AUTO = "auto"
MANUAL = "manual"

HANDOFF_SUMMARY_PROMPT = """\
You are compacting a conversation between a user and an assistant. Write a handoff summary that \
another assistant will continue from without seeing the conversation. It must carry everything \
needed to keep helping the user.

Use these headings, leaving out a heading with nothing under it:

## Progress and decisions
What the user asked for, what was found or done, and what was decided, with the reasons.

## Constraints and preferences
What the user wants or does not want, how they want answers, and any standing instructions.

## Next steps
What is still open: unanswered questions and promised follow-ups.

## Critical data
Names, identifiers, numbers, dates, links and quotes that later answers depend on. Copy them exactly.

Write facts, not a replay of the conversation. Answer with the summary only.

<messages>
{messages}
</messages>\
"""

STILL_TOO_LARGE = (
    "This conversation no longer fits the model's context, even after compacting it. "
    "Start a new chat, and paste the parts you still need."
)

_SUMMARIZER_INSTRUCTIONS = "You write compact, faithful handoff summaries of conversations."
# Large enough that the summarizer's message count never limits what it keeps; ``keep_tokens`` does.
_KEEP_ALL_MESSAGES = 1_000_000


@dataclass(kw_only=True)
class ContextMeasured(CapabilityEvent, namespace="ragbits_context", name="measured"):
    """How many tokens a model request holds, before it is sent. Not forwarded to the chat."""

    used_tokens: int
    budget_tokens: int
    window_tokens: int
    resolved: bool


@dataclass(kw_only=True)
class CompactionStarted(CapabilityEvent, namespace="ragbits_context", name="compaction_started"):
    """A compaction began before a model request; the summarizer may now run for a while."""

    reason: str


@dataclass(kw_only=True)
class ConversationCompacted(CapabilityEvent, namespace="ragbits_context", name="compacted"):
    """The history was compacted before a model request."""

    reason: str
    before_tokens: int
    after_tokens: int
    summary: str | None
    prepared: bool


def context_agui_event(event: CapabilityEvent) -> CustomEvent | None:
    """The AG-UI event of a compaction capability event; ``None`` for any other event.

    ``ContextMeasured`` stays in the run: a request's size holds the turn's tool results, which an
    app's memory may drop when the turn is stored, so the chat's gauge would rise and then fall
    back. The gauge reads the history the conversation carries, sent after a run
    (``ContextTurn.remember_stored``) and after a compaction between runs (ADR 0157).
    """
    if isinstance(event, CompactionStarted):
        return compaction_started_event(event.reason)
    if isinstance(event, ConversationCompacted):
        return compaction_event(
            reason=event.reason,
            before_tokens=event.before_tokens,
            after_tokens=event.after_tokens,
            summary=event.summary,
            prepared=event.prepared,
        )
    return None


@dataclass(frozen=True)
class Compaction:
    """What one compaction did."""

    messages: list[ModelMessage]
    reason: str
    before_tokens: int
    after_tokens: int
    summary: str | None
    prepared: bool
    """The prepared summary was swapped in: no model call was made for it."""
    changed: bool

    def event(self) -> CustomEvent:
        return compaction_event(
            reason=self.reason,
            before_tokens=self.before_tokens,
            after_tokens=self.after_tokens,
            summary=self.summary,
            prepared=self.prepared,
        )


class _RecordingModel(WrapperModel):
    """The summarizer, keeping its responses so their spend is billed as ``agent_id="compaction"``."""

    def __init__(self, wrapped: Model) -> None:
        super().__init__(wrapped)
        self.responses: list[ModelResponse] = []

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        response = await super().request(messages, model_settings, model_request_parameters)
        self.responses.append(response)
        return response


def _anchor_index(messages: Sequence[ModelMessage]) -> int | None:
    """Where the response ``estimate_context_tokens`` anchors on is: the newest with a provider-counted input."""
    return next(
        (
            i
            for i in range(len(messages) - 1, -1, -1)
            if isinstance(messages[i], ModelResponse) and messages[i].usage.input_tokens
        ),
        None,
    )


def _usage_anchor(messages: Sequence[ModelMessage]) -> str | None:
    """The anchor, told apart by ``message_mark`` and the count, as a compaction tier may rewrite its text."""
    index = _anchor_index(messages)
    if index is None:
        return None
    response = messages[index]
    assert isinstance(response, ModelResponse)
    return f"{message_mark(response)}#{response.usage.input_tokens}"


def _estimate(
    messages: Sequence[ModelMessage], *, model_request_parameters: ModelRequestParameters | None = None
) -> int:
    """``estimate_context_tokens``, without the stored instructions its anchor's count already holds."""
    used = estimate_context_tokens(messages, model_request_parameters=model_request_parameters)
    return used - _instructions_counted_twice(messages)


def _reading_anchor(messages: Sequence[ModelMessage]) -> str | None:
    """What a remembered correction of the reading is keyed by: the usage anchor, or, for a history no
    response counts any more (all of it summarized), its last message."""
    anchor = _usage_anchor(messages)
    if anchor is None and messages:
        return f"{message_mark(messages[-1])}#summary"
    return anchor


def _instructions_counted_twice(messages: Sequence[ModelMessage]) -> int:
    """The current instructions, when the anchor's count already holds a set the history no longer shows.

    ``estimate_context_tokens`` adds the current instructions when they differ from those up to the
    anchor; stored requests whose instructions were dropped look like that, though the provider counted them.
    """
    index = _anchor_index(messages)
    if index is None or _latest_instructions(messages[: index + 1]):
        return 0
    return estimate_token_count([ModelRequest(parts=[], instructions=_latest_instructions(messages))])


def _latest_instructions(messages: Sequence[ModelMessage]) -> str | None:
    return next(
        (m.instructions for m in reversed(messages) if isinstance(m, ModelRequest) and m.instructions),
        None,
    )


class ContextManagement:
    """Context management shared by every turn of an app: one per process.

    Args:
        cache: The app's cache. Spilled tool output and prepared summaries live there, with a time limit.
        summarizer: The model that writes summaries, built by the app (e.g. through its gateway).
        settings: Budget, tiers and time limits.
        instructions: What the app's summaries must keep, added to the handoff prompt.
    """

    def __init__(
        self,
        *,
        cache: TtlCache,
        summarizer: Model,
        settings: ContextSettings | None = None,
        instructions: str = "",
    ) -> None:
        self.settings = settings or ContextSettings()
        self.cache = cache
        self._summarizer = summarizer
        self.summaries = SummaryStore(cache=cache, ttl_seconds=self.settings.summary_ttl_seconds)
        escaped = instructions.replace("{", "{{").replace("}", "}}")
        self._summary_prompt = f"{HANDOFF_SUMMARY_PROMPT}\n\n{escaped}" if instructions else HANDOFF_SUMMARY_PROMPT
        self._preparing: set[str] = set()
        self._tasks: set[asyncio.Task[None]] = set()
        self._background = asyncio.Semaphore(self.settings.max_background_summaries)

    def budget(self, window_tokens: int, *, resolved: bool = True) -> ContextBudget:
        return ContextBudget(window_tokens=window_tokens, settings=self.settings, resolved=resolved)

    async def turn(self, turn: TurnContext, budget: ContextBudget) -> ContextTurn:
        """Context management of one turn.

        Bills the background summarizer spend not yet billed to a turn, so it lands in ``llm_calls``.
        """
        key = conversation_key(turn.tenant_id, turn.conversation_id)
        turn.llm_calls = turn.llm_calls + await self.summaries.take_spend(key)
        prepared = await self.summaries.get(key)
        context = ContextTurn(manager=self, turn=turn, budget=budget, prepared=prepared)
        context._reclaimed = await self.summaries.get_reclaim(key)
        return context

    def prepare_in_background(
        self, tenant_id: str, conversation_id: str, messages: Sequence[ModelMessage], budget: ContextBudget
    ) -> None:
        """Update the conversation's prepared summary after a turn, once usage passes the prepare point.

        Below that point nothing is summarized. One summary per conversation runs at a time, and at most
        ``max_background_summaries`` in all, so background work does not crowd out live turns.
        """
        key = conversation_key(tenant_id, conversation_id)
        if key in self._preparing or estimate_context_tokens(messages) < budget.prepare_tokens:
            return
        self._preparing.add(key)
        task = asyncio.create_task(self._prepare(key, list(messages)))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def wait_for_background(self) -> None:
        """Wait for the summaries being prepared (shutdown and tests)."""
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _prepare(self, key: str, messages: list[ModelMessage]) -> None:
        try:
            async with self._background:
                previous = await self.summaries.get(key)
                # Summarize only what the previous summary does not cover: it is updated in place.
                base = previous.apply(messages) if previous and previous.applies_to(messages) else messages
                compacted, calls = await self.compact_with(PriorTurns(self.summarizing()), base)
                await self.summaries.add_spend(key, calls)
                prepared = PreparedSummary.between(messages, compacted)
                if prepared is not None:
                    await self.summaries.put(key, prepared)
        except Exception:
            logger.exception("preparing the summary failed (conversation=%s)", key)
        finally:
            self._preparing.discard(key)

    async def compact_with(
        self,
        strategy: CompactionStrategy[Any],
        messages: list[ModelMessage],
        *,
        focus: str | None = None,
        tracer: Tracer | None = None,
    ) -> tuple[list[ModelMessage], list[dict[str, Any]]]:
        """Run ``strategy`` outside the agent's run, so the summarizer neither counts against the run's
        request limit nor hides its spend in the run's usage."""
        model = _RecordingModel(self._summarizer)
        compacted = await compact_now(strategy, messages, model=model, focus=focus, tracer=tracer)
        return compacted, _compaction_llm_calls(model.responses)

    def summarizing(self) -> SummarizingCompaction[Any]:
        """The summarizer of automatic compaction: keeps recent and user messages word for word."""
        return SummarizingCompaction(
            max_messages=1,
            keep_messages=_KEEP_ALL_MESSAGES,
            keep_tokens=self.settings.keep_tokens,
            keep_user_messages=True,
            incremental=True,
            summary_prompt=self._summary_prompt,
            instructions=_SUMMARIZER_INSTRUCTIONS,
        )

    def summarizing_all(self) -> SummarizingCompaction[Any]:
        """The summarizer of ``/compact``: every earlier turn goes into the summary."""
        return SummarizingCompaction(
            max_messages=1,
            keep_messages=0,
            preserve_first_user_message=False,
            incremental=True,
            summary_prompt=self._summary_prompt,
            instructions=_SUMMARIZER_INSTRUCTIONS,
        )

    def auto_tiers(self, prepared: PreparedSummaryTier) -> list[CompactionStrategy[Any]]:
        """Cheap to expensive; the tiers without a model call come first."""
        settings = self.settings
        summarize_or_drop = FallbackCompaction(
            [self.summarizing(), SlidingWindowCompaction(max_messages=1, keep_tokens=settings.keep_tokens)]
        )
        return [
            ClampOversizedMessages(max_part_chars=settings.clamp_part_chars),
            ClearToolResults(
                max_tokens=1, keep_pairs=settings.clear_keep_pairs, min_clear_tokens=settings.clear_min_tokens
            ),
            prepared,
            PriorTurns(summarize_or_drop),
        ]


@dataclass
class ContextTurn:
    """Context management of one turn: the agent's capabilities, compaction and the gauge."""

    manager: ContextManagement
    turn: TurnContext
    budget: ContextBudget
    prepared: PreparedSummary | None = None
    _reclaimed: tuple[str, int] | None = field(default=None, init=False)
    """The provider-counted response the estimate anchors on, and what compactions removed since it."""

    def capabilities(self, *, spill_tools: ToolSelector[Any] = "all") -> list[AbstractCapability[Any]]:
        """Tool output limits and budgeted compaction, for the agent of this turn.

        Args:
            spill_tools: The tools whose large output spills to the cache. Leave out tools whose
                output must not be kept anywhere, even for a while.
        """
        settings = self.manager.settings
        store = CacheOverflowStore(
            cache=self.manager.cache,
            scope=conversation_key(self.turn.tenant_id, self.turn.conversation_id),
            ttl_seconds=settings.spill_ttl_seconds,
        )
        spill = Spill(preview_chars=settings.spill_preview_chars, then=Truncate())
        limits = ToolOutputLimits(
            bands=[Band(over=settings.spill_over_chars, action=spill)], tool_filter=spill_tools, store=store
        )
        return [limits, BudgetedCompaction(context=self)]

    def over_budget(self, messages: Sequence[ModelMessage], *, pending_text: str = "") -> int | None:
        """The tokens ``messages`` and a message still to be sent hold, when that is over the budget."""
        used = self.measure(messages) + len(pending_text) // 4
        return used if used > self.budget.tokens else None

    async def compact(
        self,
        messages: list[ModelMessage],
        *,
        reason: str = AUTO,
        before_tokens: int | None = None,
        focus: str | None = None,
        tracer: Tracer | None = None,
    ) -> Compaction:
        """Compact ``messages``.

        Automatic compaction escalates through the tiers until the history is under the target,
        keeping the turn in progress. A manual one runs between turns, so there is no turn in
        progress: every turn goes into the summary. Without a focus it starts from the summary
        prepared in the background, and the summarizer folds in what that summary does not cover.
        """
        before = self.measure(messages) if before_tokens is None else before_tokens
        tier = PreparedSummaryTier(self.prepared)
        base = messages
        strategy: CompactionStrategy[Any]
        if reason == MANUAL:
            prepared = self.prepared
            if focus is None and prepared is not None and prepared.applies_to(messages):
                base = prepared.apply(messages)
                tier.used = True
            strategy = self.manager.summarizing_all()
        else:
            strategy = TieredCompaction(tiers=self.manager.auto_tiers(tier), target_tokens=self.budget.target_tokens)
        compacted, calls = await self.manager.compact_with(strategy, base, focus=focus, tracer=tracer)
        self.turn.llm_calls = self.turn.llm_calls + calls
        changed = compacted != messages
        # The provider's count anchors ``before``; take off what the compaction removed.
        reclaimed = estimate_token_count(messages) - estimate_token_count(compacted)
        if tier.used:
            self.prepared = None
        after = max(before - reclaimed, 0)
        self._remember_reclaim(messages, compacted, reclaimed, after if reason == MANUAL else None)
        if reason == MANUAL and self._reclaimed is not None and changed:
            # `/compact` runs between turns and is what the next turn starts from, so the next turn
            # reads the same number. An automatic one runs inside a run whose memory may yet be
            # stored without it (a failed or cancelled run); `remember_stored` covers that run.
            key = conversation_key(self.turn.tenant_id, self.turn.conversation_id)
            await self.manager.summaries.put_reclaim(key, self._reclaimed)
        return Compaction(
            messages=compacted,
            reason=reason,
            before_tokens=before,
            after_tokens=after,
            summary=summary_of(compacted) if changed else None,
            prepared=tier.used,
            changed=changed,
        )

    def usage_event(self, messages: Sequence[ModelMessage], *, used_tokens: int | None = None) -> CustomEvent:
        """The gauge for ``messages``: after a run, or after a compaction between runs."""
        used = self.measure(messages) if used_tokens is None else used_tokens
        return context_usage_event(
            used_tokens=used,
            budget_tokens=self.budget.tokens,
            window_tokens=self.budget.window_tokens,
            resolved=self.budget.resolved,
        )

    def prepare_in_background(self, messages: Sequence[ModelMessage]) -> None:
        self.manager.prepare_in_background(self.turn.tenant_id, self.turn.conversation_id, messages, self.budget)

    async def remember_stored(self, messages: Sequence[ModelMessage], stored: Sequence[ModelMessage]) -> CustomEvent:
        """The gauge after a run, for the history the next turn starts from.

        An app's memory may keep less than the run held, for example placeholders for tool results.
        The provider's count of the last response still holds what was dropped, so that is taken off
        here and in the next turn, until a new response brings a new count.

        Args:
            messages: The messages of the finished run.
            stored: What memory keeps of them.
        """
        anchor = _usage_anchor(stored)
        if anchor is not None and anchor == _usage_anchor(messages):
            dropped = max(estimate_token_count(messages) - estimate_token_count(stored), 0)
            self._reclaimed = (anchor, dropped)
            key = conversation_key(self.turn.tenant_id, self.turn.conversation_id)
            await self.manager.summaries.put_reclaim(key, self._reclaimed)
        return self.usage_event(stored)

    def measure(
        self, messages: Sequence[ModelMessage], *, model_request_parameters: ModelRequestParameters | None = None
    ) -> int:
        """The tokens a request with ``messages`` holds.

        The estimate anchors on the provider's count for the newest response, so what a compaction
        removed since that response is taken off, and stored instructions are not counted twice.
        """
        used = _estimate(messages, model_request_parameters=model_request_parameters)
        anchor = _reading_anchor(messages)
        if self._reclaimed is not None and anchor == self._reclaimed[0]:
            used = max(used - self._reclaimed[1], 0)
        return used

    def _remember_reclaim(
        self,
        messages: Sequence[ModelMessage],
        compacted: Sequence[ModelMessage],
        reclaimed: int,
        after: int | None,
    ) -> None:
        """Remember what a compaction took off the anchor's count.

        ``after`` is given by ``/compact`` only: its history is read again by the next turn, measured
        as stored. An automatic compaction's ``before`` holds the request's tool definitions, which
        a stored history is measured without, so a gap taken from it would count them twice.
        """
        anchor = _usage_anchor(compacted)
        if anchor is None and compacted and after is not None:
            # Nothing the provider counted is left (every turn summarized), so the estimate of the summary
            # alone would lose what the count held beyond the messages — instructions, tool definitions.
            # The reading after the compaction is kept by remembering that gap (a negative reclaim).
            self._reclaimed = (_reading_anchor(compacted) or "", _estimate(compacted) - after)
            return
        if anchor is None or anchor != _usage_anchor(messages):
            self._reclaimed = None
            return
        earlier = self._reclaimed[1] if self._reclaimed is not None and self._reclaimed[0] == anchor else 0
        self._reclaimed = (anchor, earlier + reclaimed)


@dataclass
class BudgetedCompaction(AbstractCapability[Any]):
    """Compacts before a model request that would pass the budget, and reports the request's size.

    It compacts at most once per request, down to the target. A history still over the budget
    after that ends the turn with a clear error rather than compacting again and again.
    """

    context: ContextTurn

    async def before_model_request(
        self, ctx: RunContext[Any], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        messages = list(request_context.messages)
        budget = self.context.budget
        used = self.context.measure(messages, model_request_parameters=request_context.model_request_parameters)
        if used > budget.tokens:
            await ctx.emit(CompactionStarted(reason=AUTO))
            compaction = await self.context.compact(messages, before_tokens=used, tracer=ctx.tracer)
            if compaction.after_tokens > budget.tokens:
                raise ContextWindowExceededError(STILL_TOO_LARGE)
            request_context.messages = compaction.messages
            used = compaction.after_tokens
            await ctx.emit(
                ConversationCompacted(
                    reason=compaction.reason,
                    before_tokens=compaction.before_tokens,
                    after_tokens=compaction.after_tokens,
                    summary=compaction.summary,
                    prepared=compaction.prepared,
                )
            )
        await ctx.emit(
            ContextMeasured(
                used_tokens=used,
                budget_tokens=budget.tokens,
                window_tokens=budget.window_tokens,
                resolved=budget.resolved,
            )
        )
        return request_context
