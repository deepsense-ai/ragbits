"""The agent-space parts: the turn hooks and the per-turn capability.

Four moments, each doing the least it can while holding the least it can:

- ``before_turn`` reads the corpus and renders it (one read snapshot), stashing the result on
  ``ctx.extras["memory"]``. A failure is logged and the turn runs without memory.
- the capability's ``for_turn`` hands the model what ``before_turn`` rendered — no second read.
- ``in_commit`` bumps injection telemetry for the rendered entries inside the turn transaction:
  cheap, own namespace, and atomic with the turn, so there is no detached task to drain.
- ``after_commit`` runs extraction over the committed turn's user text and emits one
  ``memory.saved`` event per stored entry, so the user sees what landed and can undo it. It runs
  under the epilogue budget: a policy whose extractor is slow needs a larger one
  (``app.set_epilogue(budget_s=...)``), never a background task of its own.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from ag_ui.core import CustomEvent
from rb2.core.capability import Capability
from rb2.core.hooks import TurnHooks

from .model import MemoryTurn
from .service import MemoryService, PreparedMemory
from .store import EXTENSION_ID

if TYPE_CHECKING:
    from rb2.db import Database, WriteView

    from . import MemoryExtension

#: The CUSTOM event a turn emits per stored entry: ``{"memory_id", "summary", "action"}``.
MEMORY_SAVED_EVENT = "memory.saved"


def memory_saved_event(memory_id: str, summary: str, action: str = "create") -> CustomEvent:
    return CustomEvent(name=MEMORY_SAVED_EVENT, value={"memory_id": memory_id, "summary": summary, "action": action})


def _scope(ctx: Any) -> tuple[str, str] | None:
    """The corpus this turn reads and writes: the principal's ``(tenant, user)``. The same rule
    the routes apply — an identified user, whether a real sign-in or the dev escape hatch's
    synthetic one — so what the panel shows and what a turn sees never disagree."""
    principal = ctx.principal
    if principal is None or not principal.user_id:
        return None
    return principal.tenant_key, principal.user_id


class MemoryHooks(TurnHooks):
    """Built when the extension is declared, before any database exists; the service is resolved
    from the database ``before_turn`` is handed and carried on the stash for the later phases."""

    def __init__(self, extension: MemoryExtension) -> None:
        self.extension = extension

    async def before_turn(self, ctx: Any, db: Database) -> None:
        scope = _scope(ctx)
        if scope is None or not self.extension.enabled or not self.extension.policy.allows_channel(ctx.channel_id):
            return
        tenant_id, user_id = scope
        service = self.extension.service_for(db)
        prepared = await service.prepare(tenant_id, user_id, ctx.conversation_id)
        if prepared is None:
            return
        ctx.extras[EXTENSION_ID] = {"prepared": prepared, "service": service}

    def in_commit(self, ctx: Any, txn: WriteView, turn_index: int) -> None:
        stash = ctx.extras.get(EXTENSION_ID)
        scope = _scope(ctx)
        if not stash or scope is None:
            return
        prepared: PreparedMemory = stash["prepared"]
        service: MemoryService = stash["service"]
        if prepared.injected:
            service.store.record_use_in(txn, scope[0], scope[1], [entry.id for entry in prepared.injected])

    async def after_commit(self, ctx: Any, turn_index: int, emit: Callable[[Any], Awaitable[None]]) -> None:
        stash = ctx.extras.get(EXTENSION_ID)
        scope = _scope(ctx)
        if not stash or scope is None or not ctx.user_text:
            return
        prepared: PreparedMemory = stash["prepared"]
        service: MemoryService = stash["service"]
        turn = MemoryTurn(
            tenant_id=scope[0],
            user_id=scope[1],
            conversation_id=ctx.conversation_id,
            user_text=ctx.user_text,
            channel_id=ctx.channel_id,
        )
        for saved in await service.remember(turn, prepared.entries):
            await emit(memory_saved_event(saved.memory_id, saved.content, saved.action))


class MemoryCapability:
    """Hands the model what ``before_turn`` rendered; nothing when memory did not apply."""

    async def for_turn(self, ctx: Any, db: Database) -> Capability:
        stash = ctx.extras.get(EXTENSION_ID)
        if not stash:
            return Capability()
        prepared: PreparedMemory = stash["prepared"]
        return Capability(context=list(prepared.blocks))


__all__ = ["MEMORY_SAVED_EVENT", "MemoryCapability", "MemoryHooks", "memory_saved_event"]
