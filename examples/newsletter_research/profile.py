"""The persistent interest profile + coverage ledger — the pipeline's cross-run memory.

FRAMEWORK GAP — a typed cross-run store: this is the one piece of state that is emphatically *not* a chat
transcript. It is a typed record the pipeline reads at the start of every weekly run and writes back
at the end — the reader's evolving interests, accumulated feedback, house style, and the ledger of
everything already covered so a paper is never sent twice. That is a cross-conversation,
tenant-scoped, schema-validated, migratable store.

The framework has no such thing. Agent memory (``TurnContext.memory``,
``core/rb2/src/rb2/core/adapter.py``) is an opaque per-conversation blob — the
opposite contract. The only structured slot beside a conversation is an untyped ``metadata JSONB``
column. So the store methods below raise ``FrameworkGap``; ``agent.py`` catches it and falls back to
an ephemeral in-memory profile for the duration of one run (which, by definition, forgets everything
the moment the process exits — exactly what a typed cross-run store would fix).
"""

from __future__ import annotations

from _gaps import FrameworkGap
from pydantic import BaseModel, Field

_NEEDS = "a typed cross-run agent profile store"


class InterestProfile(BaseModel):
    """The stored record. In a real store this model is the write-time validation schema."""

    tenant: str
    key: str = "default"
    topics: list[str] = Field(default_factory=list)
    reader_feedback: list[str] = Field(default_factory=list)
    style_notes: str = ""
    # Coverage ledger: stable ids (arXiv id / URL) of everything already shipped. Dedupe reads this.
    covered_ids: set[str] = Field(default_factory=set)


class ProfileStore:
    """Intended interface of the typed cross-run store. Every method is a framework gap today."""

    def load(self, tenant: str, key: str = "default") -> InterestProfile:
        """Load the profile for a tenant, or create a default one. (Read side of the store.)"""
        raise FrameworkGap(
            "typed cross-run profile store (read)",
            _NEEDS,
            "No tenant-scoped, schema-validated record store exists beside conversations.",
        )

    def save(self, profile: InterestProfile) -> None:
        """Persist the profile back under schema validation. (Write side of the store.)"""
        raise FrameworkGap(
            "typed cross-run profile store (write)",
            _NEEDS,
            "Writes would need schema validation + a migrations story the framework lacks.",
        )

    def mark_covered(self, tenant: str, ids: list[str], key: str = "default") -> None:
        """Append shipped item ids to the coverage ledger so future runs dedupe against them."""
        raise FrameworkGap(
            "durable coverage ledger",
            _NEEDS,
            "Cross-run dedupe needs a persisted ledger; nowhere to put it today.",
        )


def ephemeral(tenant: str, topics: list[str], style_notes: str = "") -> InterestProfile:
    """The announced fallback ``agent.py`` uses when the store raises: a profile that lives for one
    run only. Cross-run memory is precisely what's missing, so this cannot dedupe against last week."""
    return InterestProfile(tenant=tenant, topics=topics, style_notes=style_notes)
