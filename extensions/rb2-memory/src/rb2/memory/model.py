"""The memory vocabulary: what one entry is, and the closed taxonomies it is described with.

Declared once, here, so the store, the policy, the routes and the prompt rendering agree on
the words without any of them importing another. ``MemoryEntry`` is the *decrypted* value the
rest of the extension works with; the store is the only module that sees ciphertext.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import Enum
from typing import Final, Literal

from .messages import MEMORY_WITHHELD_BLANK, MEMORY_WITHHELD_CREDENTIAL, MEMORY_WITHHELD_PLACEHOLDER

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

PANEL_TYPES: Final[tuple[MemoryType, ...]] = (
    MemoryType.PREFERENCE,
    MemoryType.FACT,
    MemoryType.NOTE,
    MemoryType.DECISION,
)

#: What a candidate asks the corpus to do.
CandidateAction = Literal["create", "update", "reinforce"]


class ConsentMode(str, Enum):
    """What happens to a turn's candidates while memory is on (ADR 0191): ``ask`` holds them as
    proposals the user saves or dismisses, ``auto`` saves them at once."""

    ASK = "ask"
    AUTO = "auto"


@dataclass(frozen=True)
class MemoryConsent:
    """The deployment's consent modes: the one a user starts in, and the ones they may pick.

    ``auto`` alone is the behaviour ADR 0112 shipped. Turning memory off is the user's switch,
    available whatever the deployment allows.
    """

    default: ConsentMode = ConsentMode.AUTO
    allowed: tuple[ConsentMode, ...] = (ConsentMode.AUTO,)

    def __post_init__(self) -> None:
        # Plain strings ("ask") are read as modes and a repeated mode counts once, so a
        # declaration spelled either way means the same deployment.
        object.__setattr__(self, "default", ConsentMode(self.default))
        object.__setattr__(self, "allowed", tuple(dict.fromkeys(ConsentMode(mode) for mode in self.allowed)))
        if not self.allowed:
            raise ValueError("memory consent needs at least one allowed mode")
        if self.default not in self.allowed:
            raise ValueError(f"the default consent mode {self.default.value!r} must be one of the allowed modes")

    @property
    def choosable(self) -> bool:
        """Whether a user has a consent mode to pick — the panel shows the choice only then."""
        return len(self.allowed) > 1

    def resolve(self, chosen: ConsentMode | None) -> ConsentMode:
        """The consent mode a user is in: their own choice while the deployment still allows it,
        the default otherwise."""
        return chosen if chosen in self.allowed else self.default


@dataclass(frozen=True)
class MemorySwitch:
    """One user's switch: whether memory is on, and the consent mode that applies while it is —
    reported also while it is off, so a panel turning memory back on shows the right one."""

    enabled: bool
    consent: ConsentMode


def normalized_content(content: str) -> str:
    """The form two memory texts are compared in: punctuation dropped, whitespace collapsed and case
    folded, so "Likes tea." restates "likes  tea"."""
    unpunctuated = "".join(character for character in content if not unicodedata.category(character).startswith("P"))
    return " ".join(unpunctuated.split()).casefold()


def candidate_identity(action: str, target_id: str | None, content: str) -> tuple[str, str, str]:
    """What makes two candidates, or two of one user's proposals, the same one: the action, its
    target and the text as :func:`normalized_content` compares it."""
    return action, target_id or "", normalized_content(content)


@dataclass(frozen=True)
class MemoryEntry:
    """One remembered fact, decrypted, exactly as the policy and the routes see it. A
    ``shareable`` entry is also used in group turns; every other entry is private to its owner's
    own conversations (ADR 0193)."""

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
    shareable: bool = False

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
class MemoryProposal:
    """A candidate waiting for its owner's answer in ``ask`` mode, decrypted (ADR 0191)."""

    id: str
    tenant_id: str
    user_id: str
    conversation_id: str
    candidate: MemoryCandidate
    created_at: datetime
    expires_at: datetime
    #: For an ``update``, the text of the entry it would replace, read when the proposal is.
    previous: str | None = None
    claim_token: str | None = None
    generation: int = 0


@dataclass(frozen=True)
class TurnMemories:
    """What one turn did to memory: the entries it stored, the proposals it left waiting, and why it
    kept the rest nowhere, one message per reason, written for the person (ADR 0192)."""

    saved: list[SavedMemory] = field(default_factory=list)
    proposed: list[MemoryProposal] = field(default_factory=list)
    withheld: list[str] = field(default_factory=list)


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


class WithheldReason(str, Enum):
    """Why memory never keeps a text (ADR 0192)."""

    BLANK = "blank"
    CREDENTIAL = "credential"
    PLACEHOLDER = "placeholder"


@dataclass(frozen=True)
class Withheld:
    """Why a text is never kept as a memory, with the credential patterns that fired: what a log
    line may say about it, never the text itself."""

    reason: WithheldReason
    patterns: tuple[str, ...]

    @property
    def message(self) -> str:
        """Why the text is kept nowhere, written for the person."""
        return _WITHHELD_MESSAGES[self.reason]


_WITHHELD_MESSAGES: Final[dict[WithheldReason, str]] = {
    WithheldReason.BLANK: MEMORY_WITHHELD_BLANK,
    WithheldReason.CREDENTIAL: MEMORY_WITHHELD_CREDENTIAL,
    WithheldReason.PLACEHOLDER: MEMORY_WITHHELD_PLACEHOLDER,
}


class MemoryWithheld(MemoryRefused):
    """A text memory never keeps (ADR 0192). The message is written for the user; ``withheld`` says
    why, for a log line."""

    def __init__(self, withheld: Withheld) -> None:
        super().__init__(withheld.message)
        self.withheld = withheld


@dataclass(frozen=True)
class Screened:
    """What memory may keep of some candidates, and why it keeps the rest nowhere: one message per
    reason, written for the person and naming no text, since a widget may store what it is shown."""

    kept: list[MemoryCandidate]
    refusals: list[str]


class MemoryScreenUnavailable(Exception):
    """The policy's screen could not judge a memory text, such as when its model timed out; the
    text is then neither offered nor written (ADR 0192)."""


class MemoryProposalBusy(Exception):
    """A proposal is being saved right now, so it can be neither saved again nor dismissed until
    that save ends."""


class MemoryProposalGone(MemoryRefused):
    """A proposal can never be saved — the entry it would change is gone, or the policy no longer
    accepts it — so it was dropped rather than kept waiting. The message is written for the user."""


__all__ = [
    "MAX_CONTENT_CHARS",
    "MEMORY_TTL",
    "PANEL_TYPES",
    "TYPE_DEFINITIONS",
    "CandidateAction",
    "ConsentMode",
    "MemoryCandidate",
    "MemoryEntry",
    "MemoryConsent",
    "MemoryLayer",
    "MemoryProposal",
    "MemoryProposalBusy",
    "MemoryProposalGone",
    "MemoryProvenance",
    "MemoryRefused",
    "MemoryScreenUnavailable",
    "MemorySwitch",
    "MemoryTurn",
    "MemoryType",
    "MemoryWithheld",
    "SavedMemory",
    "Screened",
    "TurnMemories",
    "Withheld",
    "WithheldReason",
    "candidate_identity",
    "normalized_content",
]
