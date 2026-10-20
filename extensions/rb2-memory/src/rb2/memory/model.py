"""The memory vocabulary: what one entry is, and the closed taxonomies it is described with.

Declared once, here, so the store, the policy, the routes and the prompt rendering agree on
the words without any of them importing another. ``MemoryEntry`` is the *decrypted* value the
rest of the extension works with; the store is the only module that sees ciphertext.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import Enum
from typing import Literal

#: The hard limit on one entry's text — a memory is a sentence, not a document.
MAX_CONTENT_CHARS = 280


class MemoryType(str, Enum):
    """Fixed taxonomy of what a single entry represents."""

    PREFERENCE = "preference"
    FACT = "fact"
    INSTRUCTION = "instruction"
    NOTE = "note"
    DECISION = "decision"


class MemoryLayer(str, Enum):
    """Whether the user asked for the entry (``explicit``) or a turn inferred it (``inferred``)."""

    EXPLICIT = "explicit"
    INFERRED = "inferred"


class MemoryProvenance(str, Enum):
    """Who wrote the entry's text: a turn's extraction, or the user's own hand in the panel."""

    USER_TURN = "user_turn"
    USER_EDIT = "user_edit"


TYPE_DEFINITIONS: dict[MemoryType, str] = {
    MemoryType.PREFERENCE: "How the user wants the assistant to behave or communicate",
    MemoryType.FACT: "A durable property of how the user works",
    MemoryType.INSTRUCTION: "A standing directive the user gave about assistant behaviour",
    MemoryType.NOTE: "A one-off thing the user asked to note for later",
    MemoryType.DECISION: "A choice the user made that will shape later work",
}

#: How long an entry of each type stays live; ``None`` never expires. A note is short-lived by
#: design and a decision ages out; a preference, a fact and an instruction hold until edited.
MEMORY_TTL: dict[MemoryType, timedelta | None] = {
    MemoryType.NOTE: timedelta(days=30),
    MemoryType.DECISION: timedelta(days=180),
    MemoryType.PREFERENCE: None,
    MemoryType.FACT: None,
    MemoryType.INSTRUCTION: None,
}

#: What a candidate asks the corpus to do.
CandidateAction = Literal["create", "update", "reinforce"]


@dataclass(frozen=True)
class MemoryEntry:
    """One remembered fact, decrypted, exactly as the policy and the routes see it."""

    id: str
    tenant_id: str
    user_id: str
    type: MemoryType
    layer: MemoryLayer
    content: str
    provenance: MemoryProvenance
    source_conversation_id: str | None
    confidence: float
    use_count: int
    last_used_at: datetime
    reinforce_count: int
    last_reinforced_at: datetime | None
    valid_from: datetime
    valid_until: datetime | None
    created_at: datetime
    updated_at: datetime

    @property
    def expires_at(self) -> datetime | None:
        """When this entry stops being injected, or ``None`` if it never does.

        Computed from the type's TTL rather than frozen at insert time, so changing an entry's
        type re-bases its expiry instead of leaving a stale deadline behind. An explicit
        ``valid_until`` always wins.
        """
        if self.valid_until is not None:
            return self.valid_until
        ttl = MEMORY_TTL.get(self.type)
        return None if ttl is None else self.valid_from + ttl

    def is_expired(self, now: datetime) -> bool:
        expires_at = self.expires_at
        return expires_at is not None and expires_at <= now

    def is_inactive(self, now: datetime, inactive_after_days: int) -> bool:
        """Unreinforced for long enough that the panel dims it — a hint, never an eviction."""
        reference = self.last_reinforced_at or self.created_at
        return reference < now - timedelta(days=inactive_after_days)

    def with_content(self, content: str) -> MemoryEntry:
        return replace(self, content=content)


@dataclass(frozen=True)
class MemoryCandidate:
    """One memory a policy proposes to write after a turn.

    ``trigger`` carries the words of the user's message that justify the save, when the
    extractor has them — the shipped policy's own validation does not require it, but an
    LLM-backed extractor that quotes its justification lets an application refuse a candidate
    whose quote is not really in the message (the check that stops "keep this short" becoming a
    permanent preference).
    """

    content: str = ""
    type: MemoryType = MemoryType.FACT
    action: CandidateAction = "create"
    target_id: str | None = None
    confidence: float = 1.0
    trigger: str = ""

    def to_payload(self) -> dict:
        """The candidate as plain JSON — what a ``memory.proposed`` event carries (ADR 0179)."""
        return {
            "content": self.content,
            "type": self.type.value,
            "action": self.action,
            "target_id": self.target_id,
            "confidence": self.confidence,
            "trigger": self.trigger,
        }

    @classmethod
    def from_payload(cls, payload: dict) -> MemoryCandidate:
        """The candidate :meth:`to_payload` wrote. It is validated again when it is accepted, so a
        payload that drifted on the way is refused there, not trusted here."""
        action = payload.get("action")
        return cls(
            content=str(payload.get("content") or ""),
            type=MemoryType(payload.get("type") or MemoryType.FACT.value),
            action=action if action in ("create", "update", "reinforce") else "create",
            target_id=payload.get("target_id"),
            confidence=float(payload.get("confidence", 1.0)),
            trigger=str(payload.get("trigger") or ""),
        )


@dataclass(frozen=True)
class SavedMemory:
    """What a turn actually put in the corpus — the marker the user is shown."""

    memory_id: str
    content: str
    action: CandidateAction = "create"


@dataclass(frozen=True)
class MemoryTurn:
    """The one turn a policy extracts from: who, where, and the user's own words.

    ``user_text`` is deliberately a plain string and the only text here — assistant output, tool
    results, attachments and retrieved documents have no path into a stored memory unless an
    application's own policy goes and fetches them.
    """

    tenant_id: str
    user_id: str
    conversation_id: str
    user_text: str
    channel_id: str = "web"


class MemoryRefused(Exception):
    """A candidate must not be stored. The message is written for the user."""


__all__ = [
    "MAX_CONTENT_CHARS",
    "MEMORY_TTL",
    "TYPE_DEFINITIONS",
    "CandidateAction",
    "MemoryCandidate",
    "MemoryEntry",
    "MemoryLayer",
    "MemoryProvenance",
    "MemoryRefused",
    "MemoryTurn",
    "MemoryType",
    "SavedMemory",
]
