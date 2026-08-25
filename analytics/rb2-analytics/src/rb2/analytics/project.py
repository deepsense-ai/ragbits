"""Project totals folded from conversation facts, never from a second database scan."""

from __future__ import annotations

from dataclasses import dataclass

from .conversations import ConversationFact


@dataclass
class ProjectAccumulator:
    conversations: int = 0
    annotated_conversations: int = 0
    user_messages: int = 0
    assistant_messages: int = 0
    turns: int = 0
    failed_turns: int = 0
    unharvested_turns: int = 0
    tool_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    total_tokens: int = 0
    billed_calls: int = 0
    billed_input_tokens: int = 0
    billed_output_tokens: int = 0
    billed_cached_tokens: int = 0
    billed_cache_write_tokens: int = 0
    priced_calls: int = 0
    unpriced_calls: int = 0
    cost_total: float = 0.0
    latency_ms_total: int = 0
    latency_samples: int = 0
    max_latency_ms: int | None = None

    def add(self, fact: ConversationFact) -> None:
        self.conversations += 1
        self.annotated_conversations += fact.annotated
        for field in (
            "user_messages",
            "assistant_messages",
            "turns",
            "failed_turns",
            "unharvested_turns",
            "tool_calls",
            "input_tokens",
            "output_tokens",
            "cached_tokens",
            "total_tokens",
            "billed_input_tokens",
            "billed_output_tokens",
            "billed_cached_tokens",
            "billed_cache_write_tokens",
            "priced_calls",
            "unpriced_calls",
            "latency_ms_total",
            "latency_samples",
        ):
            setattr(self, field, getattr(self, field) + getattr(fact, field))
        self.billed_calls += fact.llm_calls
        if fact.cost_usd is not None:
            self.cost_total += fact.cost_usd
        if fact.max_latency_ms is not None:
            self.max_latency_ms = max(self.max_latency_ms or fact.max_latency_ms, fact.max_latency_ms)

    def as_dict(self, *, complete: bool) -> dict:
        return {
            "complete": complete,
            "conversations": self.conversations,
            "annotated_conversations": self.annotated_conversations,
            "user_messages": self.user_messages,
            "assistant_messages": self.assistant_messages,
            "messages": self.user_messages + self.assistant_messages,
            "turns": self.turns,
            "failed_turns": self.failed_turns,
            "unharvested_turns": self.unharvested_turns,
            "tool_calls": self.tool_calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_tokens": self.cached_tokens,
            "total_tokens": self.total_tokens,
            "billed_calls": self.billed_calls,
            "billed_input_tokens": self.billed_input_tokens,
            "billed_output_tokens": self.billed_output_tokens,
            "billed_cached_tokens": self.billed_cached_tokens,
            "billed_cache_write_tokens": self.billed_cache_write_tokens,
            "priced_calls": self.priced_calls,
            "unpriced_calls": self.unpriced_calls,
            "cost_usd": self.cost_total if self.priced_calls else None,
            "latency_ms_total": self.latency_ms_total,
            "latency_samples": self.latency_samples,
            "avg_latency_ms": round(self.latency_ms_total / self.latency_samples) if self.latency_samples else None,
            "max_latency_ms": self.max_latency_ms,
        }
