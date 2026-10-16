"""One analytics row per turn, built from turns, calls and AG-UI events."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime

from rb2.db.analytics import calculate, raw_rows

from ._bridge import decode_fact

USER_MESSAGE_EVENT = "ragbits.user_message"
SUBAGENTS_ACTIVITY = "SUBAGENTS"

RawRows = list[tuple[tuple, dict]]


@dataclass(frozen=True)
class TurnFact:
    tenant_id: str
    conversation_id: str
    turn_index: int
    agent: str
    #: The agent's own provider and model: from the turn rows and ``answer`` calls only, so a
    #: product call on another model (a title, memory) does not null them.
    provider: str | None
    model: str | None
    status: str | None
    created_at: datetime
    duration_ms: int | None
    source_rows: int
    failed: int
    #: 1 when the adapter harvested nothing for this turn (see TURN_STATUS_UNHARVESTED).
    #: Deliberately not folded into ``failed``: the reply was delivered and the user saw it, so
    #: counting it as a failure would report a failed turn for an exchange that looked fine.
    unharvested: int
    user_messages: int
    assistant_messages: int
    messages: int
    tool_calls: int
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    total_tokens: int
    #: Every call of the turn, product purposes included — the turn's true billed spend.
    billed_calls: int
    billed_input_tokens: int
    billed_output_tokens: int
    billed_cached_tokens: int
    billed_cache_write_tokens: int
    priced_calls: int
    unpriced_calls: int
    cost_usd: float | None
    latency_ms_total: int
    latency_samples: int

    def as_row(self) -> dict:
        row = asdict(self)
        row["created_at"] = self.created_at.isoformat()
        return row


@dataclass(frozen=True)
class SubagentFact:
    tenant_id: str
    conversation_id: str
    turn_index: int
    agent: str
    subagent: str
    at: datetime

    def as_row(self) -> dict:
        row = asdict(self)
        row["at"] = self.at.isoformat()
        return row


@dataclass(frozen=True)
class SpendFact:
    """One turn's model calls made for one purpose.

    ``purpose`` is ``"answer"`` for the agent's own run, ``"compaction"`` for compaction (including
    rows written before calls carried a purpose), or a product-defined purpose such as ``"title"``.
    ``cost_usd`` is ``None`` when no call of the group is priced.
    """

    tenant_id: str
    conversation_id: str
    turn_index: int
    agent: str
    purpose: str
    calls: int
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    priced_calls: int
    unpriced_calls: int
    cost_usd: float | None
    at: datetime

    def as_row(self) -> dict:
        row = asdict(self)
        row["at"] = self.at.isoformat()
        return row


def turn_facts(
    *,
    tenant_id: str,
    conversation_id: str,
    agent: str,
    turn_rows: RawRows,
    call_rows: RawRows,
    event_rows: RawRows,
) -> tuple[list[TurnFact], list[SubagentFact], list[SpendFact]]:
    """Join the three grains through the shared Rust calculation module."""
    result = calculate(
        "turns",
        {
            "tenant_id": tenant_id,
            "conversation_id": conversation_id,
            "agent": agent,
            "turn_rows": raw_rows(turn_rows, table="turns"),
            "call_rows": raw_rows(call_rows, table="llm_calls"),
            "event_rows": raw_rows(event_rows, table="agui_events"),
        },
    )
    return (
        [decode_fact(TurnFact, row) for row in result["turns"]],
        [decode_fact(SubagentFact, row) for row in result["subagents"]],
        [decode_fact(SpendFact, row) for row in result["spend"]],
    )
