"""Streaming summary over annotation facts used by the project scan."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime

from rb2.db.analytics import calculate

from .facts import Fact


@dataclass
class SummaryAccumulator:
    """Bounded summary state; conversation identity includes the tenant."""

    track_conversations: bool = True
    facts: int = 0
    current_facts: int = 0
    conversations: set[tuple[str, str]] = field(default_factory=set)
    dimensions: set[str] = field(default_factory=set)
    labels: set[tuple[str, str]] = field(default_factory=set)
    inexact_time_facts: int = 0
    first_at: datetime | None = None
    last_at: datetime | None = None

    def add(self, fact: Fact) -> None:
        state = calculate("summary_add", {"state": asdict(self), "fact": fact.as_row()})
        for name, value in state.items():
            if name in ("conversations", "labels"):
                value = {tuple(item) for item in value}
            elif name == "dimensions":
                value = set(value)
            elif name in ("first_at", "last_at") and value is not None:
                value = datetime.fromisoformat(value)
            setattr(self, name, value)

    def as_dict(
        self,
        *,
        total_conversations: int | None = None,
        annotated_conversations: int | None = None,
        complete: bool = True,
    ) -> dict:
        return calculate(
            "summary_finish",
            {
                "state": asdict(self),
                "total_conversations": total_conversations,
                "annotated_conversations": annotated_conversations,
                "complete": complete,
            },
        )
