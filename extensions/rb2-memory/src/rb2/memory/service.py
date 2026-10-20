"""What the hooks and the routes call: the policy applied to a store, behind the two switches.

The service is where injection and extraction are made to agree about whether memory applies
to a turn — both go through :meth:`MemoryService.applies` — so a user who switched memory off
never keeps accumulating entries they no longer see.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field

from rb2.core.capability import ContextBlock
from rb2.history.tables import now_utc

from .model import MemoryCandidate, MemoryEntry, MemoryLayer, MemoryProvenance, MemoryTurn, MemoryType, SavedMemory
from .policy import MemoryPolicy
from .store import MemoryStore

logger = logging.getLogger("serve")


@dataclass
class PreparedMemory:
    """What ``before_turn`` loaded for one turn: the corpus as it stood, the entries that were
    rendered, and the blocks the capability hands the model."""

    entries: list[MemoryEntry]
    injected: list[MemoryEntry] = field(default_factory=list)
    blocks: list[ContextBlock] = field(default_factory=list)


class MemoryService:
    def __init__(self, store: MemoryStore, policy: MemoryPolicy) -> None:
        self.store = store
        self.policy = policy

    async def applies(self, tenant_id: str, user_id: str, conversation_id: str | None) -> bool:
        return await self.store.aenabled_for(tenant_id, user_id, conversation_id)

    async def prepare(self, tenant_id: str, user_id: str, conversation_id: str | None) -> PreparedMemory | None:
        """Load and render this user's corpus for a turn; ``None`` when memory is off for it."""
        if not await self.applies(tenant_id, user_id, conversation_id):
            return None
        entries = await self.store.alist(tenant_id, user_id)
        injected = self.policy.select(entries, now_utc())
        return PreparedMemory(entries=entries, injected=injected, blocks=self.policy.render(injected))

    async def extract(self, turn: MemoryTurn, existing: Sequence[MemoryEntry]) -> list[MemoryCandidate]:
        """The policy's candidates for one turn, before any validation or write.

        Never raises (cancellation aside): a failure degrades to "no candidates" and a log line, so
        the hooks can run it as a task ahead of the commit without leaving an exception behind.
        """
        try:
            if not turn.user_text.strip():
                return []
            return list(await self.policy.extract(turn, existing))
        except Exception:
            logger.exception("[memory] extraction failed")
            return []

    async def remember(
        self,
        turn: MemoryTurn,
        existing: Sequence[MemoryEntry],
        candidates: Sequence[MemoryCandidate] | None = None,
    ) -> list[SavedMemory]:
        """Run the policy over one turn: extract, validate, deduplicate, persist, capped.

        ``candidates`` are what :meth:`extract` already returned for this turn; without them the
        turn is extracted here. Whether memory applies is checked again either way, so a user who
        switched it off while the turn ran gets nothing written.

        Never raises: this runs after the turn committed and reports back into its stream, so a
        failure degrades to "nothing was saved" and a log line.
        """
        try:
            if not turn.user_text.strip():
                return []
            if not await self.applies(turn.tenant_id, turn.user_id, turn.conversation_id):
                return []
            if candidates is None:
                candidates = await self.extract(turn, existing)
            saved: list[SavedMemory] = []
            written = 0
            for candidate in candidates:
                if written >= self.policy.max_candidates_per_turn:
                    break
                reason = self.policy.validate(candidate, existing)
                if reason is not None:
                    logger.info("[memory] rejected candidate: %s", reason)
                    continue
                resolved = self.policy.deduplicate(candidate, existing)
                if resolved is None:
                    continue
                outcome = await self.policy.persist(self.store, turn, resolved, existing)
                written += 1
                if outcome is not None:
                    saved.append(outcome)
            return saved
        except Exception:
            logger.exception("[memory] turn contributed no memories")
            return []

    async def propose(
        self,
        turn: MemoryTurn,
        existing: Sequence[MemoryEntry],
        candidates: Sequence[MemoryCandidate] | None = None,
    ) -> list[MemoryCandidate]:
        """What one turn *would* remember, for the person to accept (ADR 0179): extracted, validated
        and deduplicated as :meth:`remember` does, capped the same, but nothing new is written. A
        reinforce adds no content — it raises the weight of an entry the person already keeps — so
        there is nothing to consent to, and it is applied here; only creates and updates are
        proposed. Accepted later through :meth:`accept`.

        Never raises, for the reason :meth:`remember` does not."""
        try:
            if not turn.user_text.strip():
                return []
            if not await self.applies(turn.tenant_id, turn.user_id, turn.conversation_id):
                return []
            if candidates is None:
                candidates = await self.extract(turn, existing)
            proposals: list[MemoryCandidate] = []
            for candidate in candidates:
                if len(proposals) >= self.policy.max_candidates_per_turn:
                    break
                reason = self.policy.validate(candidate, existing)
                if reason is not None:
                    logger.info("[memory] rejected candidate: %s", reason)
                    continue
                resolved = self.policy.deduplicate(candidate, existing)
                if resolved is None:
                    continue
                if resolved.action == "reinforce":
                    await self.policy.persist(self.store, turn, resolved, existing)
                    continue
                proposals.append(resolved)
            return proposals
        except Exception:
            logger.exception("[memory] turn proposed no memories")
            return []

    async def accept(self, turn: MemoryTurn, candidates: Sequence[MemoryCandidate]) -> list[SavedMemory]:
        """Store what the person accepted from :meth:`propose` — validated, deduplicated and capped
        again against the corpus as it stands *now* (an entry may have been deleted, memory switched
        off, the corpus filled since). Returns what actually landed, which may be less than was
        offered."""
        try:
            existing = await self.store.alist(turn.tenant_id, turn.user_id)
        except Exception:
            logger.exception("[memory] accepting proposed memories failed")
            return []
        return await self.remember(turn, existing, list(candidates))

    async def create_note(self, tenant_id: str, user_id: str, content: str, memory_type: MemoryType) -> MemoryEntry:
        """Store an entry the user typed by hand. Skips the policy's validation beyond what the
        request schema enforces — this is the user's own text — but not the cap: storage is
        finite regardless of who wrote it. Raises :class:`MemoryRefused` when it is full."""
        return await self.policy.create(
            self.store,
            tenant_id,
            user_id,
            content=content,
            memory_type=memory_type,
            layer=MemoryLayer.EXPLICIT,
            provenance=MemoryProvenance.USER_EDIT,
        )


__all__ = ["MemoryService", "PreparedMemory"]
