"""Streaming summary over annotation facts used by the project scan."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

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
        self.facts += 1
        self.current_facts += int(fact.is_current)
        if self.track_conversations:
            self.conversations.add((fact.tenant_id, fact.conversation_id))
        self.dimensions.add(fact.dimension)
        self.labels.add((fact.dimension, fact.label))
        self.inexact_time_facts += int(not fact.time_exact)
        if fact.time_exact:
            self.first_at = fact.at if self.first_at is None else min(self.first_at, fact.at)
            self.last_at = fact.at if self.last_at is None else max(self.last_at, fact.at)

    def as_dict(
        self,
        *,
        total_conversations: int | None = None,
        annotated_conversations: int | None = None,
        complete: bool = True,
    ) -> dict:
        annotated = len(self.conversations) if annotated_conversations is None else annotated_conversations
        out: dict = {
            "complete": complete,
            "facts": self.facts,
            "current_facts": self.current_facts,
            "sticky_only_facts": self.facts - self.current_facts,
            "annotated_conversations": annotated,
            "dimensions": len(self.dimensions),
            "labels": len(self.labels),
            "inexact_time_facts": self.inexact_time_facts,
        }
        if self.facts:
            out["first_at"] = self.first_at.isoformat() if self.first_at else None
            out["last_at"] = self.last_at.isoformat() if self.last_at else None
        if total_conversations is not None:
            out["total_conversations"] = total_conversations
            out["annotated_share"] = annotated / total_conversations if total_conversations else None
        return out
