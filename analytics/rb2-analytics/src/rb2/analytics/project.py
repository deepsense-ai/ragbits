"""Project totals folded from conversation facts, never from a second database scan."""

from __future__ import annotations

from dataclasses import asdict, dataclass

from rb2.db.analytics import calculate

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
        state = calculate("project_add", {"state": asdict(self), "fact": fact.as_row()})
        for name in self.__dataclass_fields__:
            setattr(self, name, state[name])

    def as_dict(self, *, complete: bool) -> dict:
        return calculate("project_finish", {"state": asdict(self), "complete": complete})
