"""One analytics row per turn, built from turns, calls and AG-UI events."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime

from rb2.history.aggregate import total_tokens
from rb2.history.pricing import call_row_cost_usd
from rb2.history.tables import TURN_STATUS_UNHARVESTED

USER_MESSAGE_EVENT = "ragbits.user_message"
SUBAGENTS_ACTIVITY = "SUBAGENTS"

RawRows = list[tuple[tuple, dict]]


@dataclass(frozen=True)
class TurnFact:
    tenant_id: str
    conversation_id: str
    turn_index: int
    agent: str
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


def _one(values: set[str]) -> str | None:
    return next(iter(values)) if len(values) == 1 else None


def turn_facts(
    *,
    tenant_id: str,
    conversation_id: str,
    agent: str,
    turn_rows: RawRows,
    call_rows: RawRows,
    event_rows: RawRows,
) -> tuple[list[TurnFact], list[SubagentFact]]:
    """Join the three core grains once and return flat turn and sub-agent rows."""
    turns: dict[int, list[dict]] = defaultdict(list)
    calls: dict[int, list[dict]] = defaultdict(list)
    events: dict[int, list[dict]] = defaultdict(list)
    for key, row in turn_rows:
        turns[key[2]].append(row)
    for key, row in call_rows:
        calls[key[2]].append(row)
    for _key, row in event_rows:
        index = row.get("turn_index")
        if isinstance(index, int):
            events[index].append(row)

    facts: list[TurnFact] = []
    subagents: list[SubagentFact] = []
    for turn_index in sorted(set(turns) | set(calls) | set(events)):
        raw_turns = turns[turn_index]
        raw_calls = calls[turn_index]
        raw_events = events[turn_index]
        timestamps = [
            row["created_at"]
            for row in [*raw_turns, *raw_calls, *raw_events]
            if isinstance(row.get("created_at"), datetime)
        ]
        if not timestamps:
            continue

        latencies = [row["latency_ms"] for row in raw_turns if isinstance(row.get("latency_ms"), int)]
        costs = [call_row_cost_usd(row) for row in raw_calls]
        providers = {value for row in [*raw_turns, *raw_calls] if isinstance((value := row.get("provider")), str)}
        models = {value for row in [*raw_turns, *raw_calls] if isinstance((value := row.get("model")), str)}
        statuses = {value for row in raw_turns if isinstance((value := row.get("status")), str)}
        status = "error" if "error" in statuses else _one(statuses)

        user_messages = assistant_messages = 0
        seen_subagents: set[str] = set()
        for event_row in raw_events:
            event = event_row.get("event")
            if not isinstance(event, dict):
                continue
            event_type = event_row.get("event_type")
            if event_type == "TEXT_MESSAGE_START":
                assistant_messages += 1
            elif event_type == "CUSTOM" and event.get("name") == USER_MESSAGE_EVENT:
                user_messages += 1
            elif event_type == "ACTIVITY_SNAPSHOT" and event.get("activityType") == SUBAGENTS_ACTIVITY:
                content = event.get("content")
                entries = content.get("subagents") if isinstance(content, dict) else None
                if isinstance(entries, list):
                    for entry in entries:
                        label = entry.get("label") if isinstance(entry, dict) else None
                        if isinstance(label, str):
                            seen_subagents.add(label)

        at = min(timestamps)
        subagents.extend(
            SubagentFact(tenant_id, conversation_id, turn_index, agent, label, at) for label in sorted(seen_subagents)
        )
        facts.append(
            TurnFact(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                turn_index=turn_index,
                agent=agent,
                provider=_one(providers),
                model=_one(models),
                status=status,
                created_at=at,
                duration_ms=max(latencies) if latencies else None,
                source_rows=len(raw_turns),
                failed=int(status == "error"),
                unharvested=int(status == TURN_STATUS_UNHARVESTED),
                user_messages=user_messages,
                assistant_messages=assistant_messages,
                messages=user_messages + assistant_messages,
                tool_calls=sum(row.get("tool_calls") or 0 for row in raw_turns),
                input_tokens=sum(row.get("input_tokens") or 0 for row in raw_turns),
                output_tokens=sum(row.get("output_tokens") or 0 for row in raw_turns),
                cached_tokens=sum(row.get("cached_tokens") or 0 for row in raw_turns),
                total_tokens=sum(total_tokens(row) for row in raw_turns),
                billed_calls=len(raw_calls),
                billed_input_tokens=sum(row.get("input_tokens") or 0 for row in raw_calls),
                billed_output_tokens=sum(row.get("output_tokens") or 0 for row in raw_calls),
                billed_cached_tokens=sum(row.get("cached_tokens") or 0 for row in raw_calls),
                billed_cache_write_tokens=sum(row.get("cache_write_tokens") or 0 for row in raw_calls),
                priced_calls=sum(cost is not None for cost in costs),
                unpriced_calls=sum(cost is None for cost in costs),
                cost_usd=(
                    sum(cost for cost in costs if cost is not None) if any(cost is not None for cost in costs) else None
                ),
                latency_ms_total=sum(latencies),
                latency_samples=len(latencies),
            )
        )
    return facts, subagents
