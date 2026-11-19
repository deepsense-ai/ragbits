"""The summary that replaces earlier turns, prepared before it is needed (ADR 0157).

A summary is pydantic-ai-harness's: a request whose ``SystemPromptPart`` starts with
:data:`SUMMARY_PREFIX`, which the harness's incremental summarizer finds and updates in place.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from pydantic_ai import ModelMessagesTypeAdapter
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    RetryPromptPart,
    SystemPromptPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.tools import RunContext
from pydantic_ai_harness.compaction import CompactionStrategy, SupportsFocus, is_pinned

from pydantic import ValidationError

from .cache import TtlCache

SUMMARY_PREFIX = "Summary of previous conversation:\n\n"
"""How pydantic-ai-harness's ``SummarizingCompaction`` marks its summary."""

SUMMARY_COLLECTION = "ragbits_context_summary"
SPEND_COLLECTION = "ragbits_context_spend"
RECLAIM_COLLECTION = "ragbits_context_reclaim"


def is_summary_part(part: object) -> bool:
    """True for the system part that holds a compaction summary."""
    return isinstance(part, SystemPromptPart) and part.content.startswith(SUMMARY_PREFIX)


def summary_of(messages: Sequence[ModelMessage]) -> str | None:
    """The text of the newest compaction summary in ``messages``."""
    for message in reversed(messages):
        for part in reversed(message.parts):
            if is_summary_part(part):
                return part.content[len(SUMMARY_PREFIX) :]
    return None


def message_mark(message: ModelMessage) -> str:
    """What identifies a message whatever happens to its text.

    Redaction rewrites text before memory is stored, so a prepared summary finds the messages it
    covers by kind, time, run and tool-call ids instead.
    """
    call_ids = [
        part.tool_call_id
        for part in message.parts
        if isinstance(part, (ToolCallPart, ToolReturnPart, RetryPromptPart)) and part.tool_call_id
    ]
    timestamp = message.timestamp.isoformat() if message.timestamp else ""
    return "|".join((message.kind, timestamp, message.run_id or "", ",".join(call_ids)))


def current_turn_start(messages: Sequence[ModelMessage]) -> int:
    """Where the newest turn starts: its user request, or the tool call before it.

    pydantic-ai merges a new question into a request that also returns tool results, so such a
    request starts the turn one message earlier, at the response that made the calls; no tool call
    is then cut from its result.
    """
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if isinstance(message, ModelRequest) and any(
            isinstance(part, UserPromptPart) and not is_pinned(part) for part in message.parts
        ):
            returns_results = any(isinstance(part, (ToolReturnPart, RetryPromptPart)) for part in message.parts)
            return index - 1 if returns_results and index > 0 else index
    return 0


@dataclass
class PriorTurns:
    """A strategy applied to the turns before the current one, which is always kept as it is."""

    strategy: CompactionStrategy[Any]

    async def compact(self, messages: list[ModelMessage], ctx: RunContext[Any]) -> list[ModelMessage]:
        end = current_turn_start(messages)
        if end == 0:
            return messages
        compacted = await self.strategy.compact(messages[:end], ctx)
        return [*compacted, *messages[end:]]

    def with_focus(self, focus: str) -> PriorTurns:
        if isinstance(self.strategy, SupportsFocus):
            return replace(self, strategy=self.strategy.with_focus(focus))
        return self


@dataclass(frozen=True)
class PreparedSummary:
    """The first ``covered`` messages of a history, already compacted to ``replacement``."""

    covered: int
    mark: str
    """``message_mark`` of the last covered message."""
    source_length: int
    """How long the history was when the summary was prepared."""
    replacement: list[ModelMessage]

    @classmethod
    def between(cls, original: Sequence[ModelMessage], compacted: Sequence[ModelMessage]) -> PreparedSummary | None:
        """What a compaction did: the messages it replaced, and what replaced them.

        The messages that both histories end with were kept as they are; everything before them was
        compacted. ``None`` when nothing was.
        """
        kept = 0
        while kept < min(len(original), len(compacted)) and original[-1 - kept] == compacted[-1 - kept]:
            kept += 1
        covered = len(original) - kept
        if covered == 0:
            return None
        return cls(
            covered=covered,
            mark=message_mark(original[covered - 1]),
            source_length=len(original),
            replacement=list(compacted[: len(compacted) - kept]),
        )

    @property
    def summary(self) -> str | None:
        return summary_of(self.replacement)

    def applies_to(self, messages: Sequence[ModelMessage]) -> bool:
        return 0 < self.covered <= len(messages) and message_mark(messages[self.covered - 1]) == self.mark

    def apply(self, messages: Sequence[ModelMessage]) -> list[ModelMessage]:
        return [*self.replacement, *messages[self.covered :]]

    def to_cache(self) -> dict[str, Any]:
        return {
            "covered": self.covered,
            "mark": self.mark,
            "source_length": self.source_length,
            "replacement": ModelMessagesTypeAdapter.dump_json(self.replacement).decode(),
        }

    @classmethod
    def from_cache(cls, value: dict[str, Any]) -> PreparedSummary:
        return cls(
            covered=value["covered"],
            mark=value["mark"],
            source_length=value["source_length"],
            replacement=ModelMessagesTypeAdapter.validate_json(value["replacement"]),
        )


@dataclass
class PreparedSummaryTier:
    """A compaction tier with no model call: swaps in the summary prepared in the background."""

    prepared: PreparedSummary | None
    used: bool = False

    async def compact(self, messages: list[ModelMessage], ctx: RunContext[Any]) -> list[ModelMessage]:
        if self.prepared is None or not self.prepared.applies_to(messages):
            return messages
        self.used = True
        return self.prepared.apply(messages)


@dataclass(frozen=True)
class SummaryStore:
    """Prepared summaries, and the summarizer spend not yet billed to a turn, per ``conversation_key``.

    The spend is read, changed and written back under a process lock; with replicas sharing the
    cache, a spend added on one while another bills it can still be lost.
    """

    cache: TtlCache
    ttl_seconds: float
    _spend_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, compare=False, repr=False)

    async def get(self, key: str) -> PreparedSummary | None:
        value = await self.cache.get(key, collection=SUMMARY_COLLECTION)
        if value is None:
            return None
        try:
            return PreparedSummary.from_cache(value)
        except (KeyError, TypeError, ValidationError):
            return None

    async def put(self, key: str, prepared: PreparedSummary) -> None:
        await self.cache.put(key, prepared.to_cache(), collection=SUMMARY_COLLECTION, ttl=self.ttl_seconds)

    async def add_spend(self, key: str, llm_calls: list[dict[str, Any]]) -> None:
        if not llm_calls:
            return
        async with self._spend_lock:
            pending = await self.cache.get(key, collection=SPEND_COLLECTION) or {"llm_calls": []}
            value = {"llm_calls": [*pending["llm_calls"], *llm_calls]}
            await self.cache.put(key, value, collection=SPEND_COLLECTION, ttl=self.ttl_seconds)

    async def get_reclaim(self, key: str) -> tuple[str, int] | None:
        """The anchor response of the stored history, and the tokens its count holds that memory did not keep."""
        value = await self.cache.get(key, collection=RECLAIM_COLLECTION)
        if value is None:
            return None
        return value["anchor"], value["tokens"]

    async def put_reclaim(self, key: str, reclaim: tuple[str, int]) -> None:
        anchor, tokens = reclaim
        value = {"anchor": anchor, "tokens": tokens}
        await self.cache.put(key, value, collection=RECLAIM_COLLECTION, ttl=self.ttl_seconds)

    async def take_spend(self, key: str) -> list[dict[str, Any]]:
        async with self._spend_lock:
            pending = await self.cache.get(key, collection=SPEND_COLLECTION)
            if pending is None:
                return []
            await self.cache.delete(key, collection=SPEND_COLLECTION)
        return list(pending["llm_calls"])
