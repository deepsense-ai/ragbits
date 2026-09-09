"""Application policy for logical turn content before the durable transaction."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from .adapter import MemoryOutcome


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
    just as it waits for a commit already in flight. Configuring a policy suppresses
    the early title write; the returned title is installed in the final transaction.

    Applies to buffered turn content, not arbitrary extension writes, independent
    uploads, or SDK-managed sessions. Such writers need their own policy. Encryption
    is a separate Database value codec and covers all stored values.
    """

    async def prepare(self, record: TurnRecord) -> TurnRecord: ...
