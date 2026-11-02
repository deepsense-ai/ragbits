"""The agent-space parts: the turn hooks and the per-turn capability.

Six moments, each doing the least it can while holding the least it can:

- ``before_turn`` reads the corpus and renders it (one read snapshot), stashing the result on
  ``ctx.extras["memory"]``. A failure is logged and the turn runs without memory. When the turn
  has user text it also starts extraction as a task: the extractor needs only that text and the
  corpus just read, so its model call overlaps the agent's reply instead of following it. A group
  turn — on a channel the policy shares, or by a guest in someone else's conversation — renders
  only the user's shareable entries and starts no extraction (ADR 0193).
- the capability's ``for_turn`` hands the model what ``before_turn`` rendered — no second read.
- ``in_commit`` bumps injection telemetry for the rendered entries inside the turn transaction:
  cheap, own namespace, and atomic with the turn.
- ``after_commit`` takes that extraction, which read the user's text as written. The policy's
  screen then judges every candidate's own text before it is offered or written (ADR 0192), so
  memory keeps nothing the application's redaction finds, whatever its persistence policy did to
  the record (ADR 0083). It settles the candidates by the user's consent mode — after checking
  again that memory applies, since the user may have switched it off mid-turn. In
  ``auto`` it validates, deduplicates and stores them and emits one ``memory.saved`` event per
  stored entry, so the user sees what landed and can undo it; in ``ask`` it stores them as
  proposals and emits one ``memory.proposed`` event each, so the user can save or dismiss them
  (ADR 0191). Whatever either screen kept nowhere is announced too, one ``memory.withheld`` event
  per reason, so the person learns the memory was not saved. A channel the policy names as proposing
  skips the consent mode: what the turn
  would remember goes out as one ``memory.proposed`` event for the channel to ask about (ADR 0179).
  All of it runs under the epilogue budget, and the extraction's model calls are billed however it
  ends (ADR 0163).
- ``on_turn_abandoned`` — a turn that will not reach ``after_commit`` — cancels the extraction
  and bills what it already spent. Extraction writes nothing, so such a turn stores nothing.

The extraction lives on the hooks, keyed by conversation, never in ``ctx.extras``: a persistence
policy may copy the turn's extension state, and a running task is not state. One turn per
conversation commits at a time, so the key cannot be taken by the next turn before this one ends.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from ag_ui.core import CustomEvent
from rb2.core.capability import Capability
from rb2.core.hooks import TurnHooks
from rb2.core.usage import bind_llm_call_sink, record_llm_calls, reset_llm_call_sink

from .model import MemoryCandidate, MemoryEntry, MemoryProposal, MemoryTurn
from .service import MemoryService, PreparedMemory
from .store import EXTENSION_ID

if TYPE_CHECKING:
    from rb2.db import Database, WriteView

    from . import MemoryExtension

#: The CUSTOM event a turn emits per stored entry: ``{"memory_id", "summary", "action"}``.
MEMORY_SAVED_EVENT = "memory.saved"
#: The CUSTOM event for what waits on the person's answer. In ``ask`` mode a turn emits one per
#: stored proposal, ``{"proposal_id", "summary", "action", "type", "expires_at", "previous"}``, where
#: ``previous`` is the text an ``update`` would replace (ADR 0191). A turn on a proposing channel
#: emits one in all, ``{"candidates": [MemoryCandidate.to_payload(), ...]}`` (ADR 0179). Live only,
#: like every after-commit event.
MEMORY_PROPOSED_EVENT = "memory.proposed"
#: The CUSTOM event for what a turn kept nowhere because a screen refused it (ADR 0192):
#: ``{"reason"}``, one per reason, written for the person. It names no text, since a widget that
#: keeps its own transcripts stores it. Live only, like every after-commit event.
MEMORY_WITHHELD_EVENT = "memory.withheld"


def memory_saved_event(memory_id: str, summary: str, action: str = "create") -> CustomEvent:
    return CustomEvent(name=MEMORY_SAVED_EVENT, value={"memory_id": memory_id, "summary": summary, "action": action})


def memory_proposal_event(proposal: MemoryProposal) -> CustomEvent:
    candidate = proposal.candidate
    return CustomEvent(
        name=MEMORY_PROPOSED_EVENT,
        value={
            "proposal_id": proposal.id,
            "summary": candidate.content,
            "action": candidate.action,
            "type": candidate.type.value,
            "expires_at": proposal.expires_at.isoformat(),
            "previous": proposal.previous,
        },
    )


def memory_withheld_event(reason: str) -> CustomEvent:
    return CustomEvent(name=MEMORY_WITHHELD_EVENT, value={"reason": reason})


def memory_proposed_event(candidates: list[MemoryCandidate]) -> CustomEvent:
    return CustomEvent(
        name=MEMORY_PROPOSED_EVENT, value={"candidates": [candidate.to_payload() for candidate in candidates]}
    )


def _scope(ctx: Any) -> tuple[str, str] | None:
    """The corpus this turn reads and writes: the principal's ``(tenant, user)``. The same rule
    the routes apply — an identified user, whether a real sign-in or the dev escape hatch's
    synthetic one — so what the panel shows and what a turn sees never disagree."""
    principal = ctx.principal
    if principal is None or not principal.user_id:
        return None
    return principal.tenant_key, principal.user_id


@dataclass
class _Extraction:
    """One turn's extraction: the task, the model calls it records, and the text it read."""

    task: asyncio.Task[list[MemoryCandidate]]
    calls: list[dict]
    text: str


class MemoryHooks(TurnHooks):
    """Built when the extension is declared, before any database exists; the service is resolved
    from the database ``before_turn`` is handed and carried on the stash for the later phases."""

    def __init__(self, extension: MemoryExtension) -> None:
        self.extension = extension
        # Each conversation's extraction in flight, from before_turn to after_commit or abandonment.
        self._extractions: dict[tuple[str, str], _Extraction] = {}

    async def before_turn(self, ctx: Any, db: Database) -> None:
        scope = _scope(ctx)
        if scope is None or not self.extension.enabled or not self.extension.policy.allows_channel(ctx.channel_id):
            return
        service = self.extension.service_for(db)
        group = self._group_turn(ctx, scope)
        prepared = await service.prepare(scope[0], scope[1], ctx.conversation_id, group_turn=group)
        if prepared is None:
            return
        ctx.extras[EXTENSION_ID] = {"prepared": prepared, "service": service, "group": group}
        if not group and ctx.user_text and ctx.user_text.strip():
            self._start_extraction(ctx, service, self._turn(ctx, scope), prepared)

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
        if not stash or scope is None:
            return
        if not ctx.user_text or stash.get("group", False):
            self.on_turn_abandoned(ctx)  # the committed text is gone, so its extraction is moot
            return
        prepared: PreparedMemory = stash["prepared"]
        service: MemoryService = stash["service"]
        extraction = self._extractions.pop(self._key(ctx), None)
        turn = self._turn(ctx, scope)
        candidates = None
        if extraction is not None:
            turn = replace(turn, user_text=extraction.text)
            # Billed through the commit's sink however the await ends — the extraction may finish
            # after the turn's own calls were written, or the epilogue budget may cancel it here.
            try:
                if not extraction.task.cancelled():
                    candidates = await extraction.task
            finally:
                record_llm_calls(extraction.calls)
        if self.extension.policy.proposes_on(ctx.channel_id):
            # A channel with no panel to undo a write asks first (ADR 0179): the channel turns the
            # proposal into a question and accepts it through `MemoryService.accept`.
            proposals = await service.propose(turn, prepared.entries, candidates)
            if proposals:
                await emit(memory_proposed_event(proposals))
            return
        settled = await service.settle(turn, prepared.entries, candidates)
        for saved in settled.saved:
            await emit(memory_saved_event(saved.memory_id, saved.content, saved.action))
        for proposal in settled.proposed:
            await emit(memory_proposal_event(proposal))
        for reason in settled.withheld:
            await emit(memory_withheld_event(reason))

    def on_turn_abandoned(self, ctx: Any) -> None:
        extraction = self._extractions.pop(self._key(ctx), None)
        if extraction is None:
            return
        extraction.task.cancel()
        record_llm_calls(extraction.calls)

    def _start_extraction(self, ctx: Any, service: MemoryService, turn: MemoryTurn, prepared: PreparedMemory) -> None:
        calls: list[dict] = []
        task = asyncio.create_task(self._extract_into(service, turn, prepared.entries, calls))
        task.add_done_callback(self._settle)
        self._extractions[self._key(ctx)] = _Extraction(task=task, calls=calls, text=turn.user_text)

    def _group_turn(self, ctx: Any, scope: tuple[str, str]) -> bool:
        """Whether people besides the user see this turn: a channel the policy shares, or a guest
        writing in a conversation someone else owns (ADR 0017).

        A shared location's own turn is neither (ADR 0197): the corpus is the location's — every entry in
        it was accepted into the location, by someone in it — and everyone who reads the turn is the
        location. No person's memory is in that corpus to withhold, so the policy's shared channels do
        not narrow it; a guest writing in another account's conversation still does."""
        guest = ctx.owner_user_id is not None and ctx.owner_user_id != scope[1]
        if getattr(ctx.principal, "is_service_account", False):
            return guest
        return guest or self.extension.policy.shares_channel(ctx.channel_id)

    @staticmethod
    def _key(ctx: Any) -> tuple[str, str]:
        return ctx.principal.tenant_key, ctx.conversation_id

    @staticmethod
    async def _extract_into(
        service: MemoryService, turn: MemoryTurn, existing: list[MemoryEntry], calls: list[dict]
    ) -> list[MemoryCandidate]:
        """Extract with the extraction's model calls collected in ``calls`` rather than in whatever
        phase was bound when the task started, for ``after_commit`` to bill."""
        token = bind_llm_call_sink(calls.extend)
        try:
            return await service.extract(turn, existing)
        finally:
            reset_llm_call_sink(token)

    @staticmethod
    def _settle(task: asyncio.Task[list[MemoryCandidate]]) -> None:
        """Retrieve any exception, so a task whose result nobody awaits never warns."""
        if not task.cancelled():
            task.exception()

    @staticmethod
    def _turn(ctx: Any, scope: tuple[str, str]) -> MemoryTurn:
        return MemoryTurn(
            tenant_id=scope[0],
            user_id=scope[1],
            conversation_id=ctx.conversation_id,
            user_text=ctx.user_text,
            channel_id=ctx.channel_id,
        )


class MemoryCapability:
    """Hands the model what ``before_turn`` rendered; nothing when memory did not apply."""

    async def for_turn(self, ctx: Any, db: Database) -> Capability:
        stash = ctx.extras.get(EXTENSION_ID)
        if not stash:
            return Capability()
        prepared: PreparedMemory = stash["prepared"]
        return Capability(context=list(prepared.blocks))


__all__ = [
    "MEMORY_PROPOSED_EVENT",
    "MEMORY_SAVED_EVENT",
    "MEMORY_WITHHELD_EVENT",
    "MemoryCapability",
    "MemoryHooks",
    "memory_proposal_event",
    "memory_proposed_event",
    "memory_saved_event",
    "memory_withheld_event",
]
