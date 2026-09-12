"""Application policy for logical turn content before the durable transaction."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from .adapter import MemoryOutcome
from .events import assistant_text_from_events

if TYPE_CHECKING:
    from .adapter import TurnContext


class PersistencePolicyError(RuntimeError):
    """Content preparation refused persistence, without exposing content in errors."""


@dataclass
class TurnRecord:
    """Content an application may transform before persistence (ADR 0083).

    Identity, permissions, run IDs and blob grants stay under runtime control.
    The runtime supplies detached content, so transforming events does not mutate
    objects already delivered to the client. A policy returns the complete record.
    """

    events: list[dict]
    memory: MemoryOutcome | None
    usage: dict
    llm_calls: list[dict]
    title: str | None
    user_text: str | None
    extension_state: dict = field(default_factory=dict)


class PersistencePolicy(Protocol):
    """Awaited after the adapter finishes, before opening the write transaction.

    Raising refuses persistence; no plaintext fallback. The policy must bound its
    external work. Cancellation waits for this preparation and the ensuing commit,
    just as it waits for a commit already in flight. The returned record is written
    back through ``apply_record`` — the one place its fields reach the turn. A policy
    does not by itself change when the title is written: an application whose policy
    transforms the title also sets the runtime's ``defer_title`` flag, or the original
    title lands at first contact and the returned one is ignored as a late duplicate.

    Applies to buffered turn content, not arbitrary extension writes, independent
    uploads, or SDK-managed sessions. Such writers need their own policy. Encryption
    is a separate Database value codec and covers all stored values.

    A policy may declare ``extension_state_keys`` as a tuple of extension IDs whose
    content it prepares. Only those entries are detached and passed to the policy;
    other turn scratch values (including live services) retain their identity. When
    omitted, all extension state is detached, preserving the original contract.
    """

    async def prepare(self, record: TurnRecord) -> TurnRecord: ...


def apply_record(record: TurnRecord, ctx: TurnContext, events: list[dict], usage: dict) -> str | None:
    """Write a prepared record back onto the turn, in place; return its title (ADR 0083).

    The single write-back after ``PersistencePolicy.prepare``. ``events`` and ``usage``
    are the runtime's own lists/dicts, replaced in place so every later reader — the
    persist, the epilogue, post-commit hooks — sees the transformed content through the
    same objects. ``ctx`` receives the memory outcome, model calls, extension state,
    usage and the user/assistant prose. Identity, permissions and run ids are not on the
    record and stay untouched.
    """
    events[:] = record.events
    usage.clear()
    usage.update(record.usage)
    ctx.memory_outcome = record.memory
    ctx.llm_calls = record.llm_calls
    ctx.extras = record.extension_state
    ctx.usage = record.usage
    ctx.user_text = record.user_text
    ctx.assistant_text = assistant_text_from_events(record.events)
    return record.title
