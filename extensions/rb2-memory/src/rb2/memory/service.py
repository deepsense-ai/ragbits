"""What the hooks and the routes call: the policy applied to a store, behind the two switches.

The service is where injection and extraction are made to agree about whether memory applies
to a turn — both go through :meth:`MemoryService.applies` — so a user who switched memory off
never keeps accumulating entries they no longer see. It is also where the user's consent mode is
honoured (ADR 0191): :meth:`MemoryService.settle` saves a turn's candidates at once in ``auto``
and holds them as proposals in ``ask``. A channel the policy names as proposing goes through
:meth:`MemoryService.propose` and :meth:`MemoryService.accept` instead (ADR 0179).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import timedelta

from rb2.ext import ContextBlock
from rb2.ext.record import now_utc

from .guard import withheld
from .model import (
    ConsentMode,
    MemoryCandidate,
    MemoryConsent,
    MemoryEntry,
    MemoryLayer,
    MemoryProposal,
    MemoryProposalGone,
    MemoryProvenance,
    MemoryRefused,
    MemoryScreenUnavailable,
    MemorySwitch,
    MemoryTurn,
    MemoryType,
    MemoryWithheld,
    SavedMemory,
    Screened,
    TurnMemories,
    Withheld,
    WithheldReason,
    candidate_identity,
)
from .policy import (
    GROUP_TURN_BLOCK,
    MEMORY_FULL,
    MEMORY_OFF,
    MEMORY_OFF_IN_CONVERSATION,
    MEMORY_PROPOSAL_UNSAVABLE,
    MEMORY_SCREEN_UNAVAILABLE,
    MEMORY_UPDATE_TARGET_GONE,
    MemoryPolicy,
)
from .store import MemoryStore

logger = logging.getLogger("serve")


def _no_text(_data: None) -> str:
    return ""


@dataclass
class PreparedMemory:
    """What ``before_turn`` loaded for one turn: the corpus as it stood, the entries that were
    rendered, and the blocks the capability hands the model."""

    entries: list[MemoryEntry]
    injected: list[MemoryEntry] = field(default_factory=list)
    blocks: list[ContextBlock] = field(default_factory=list)


class MemoryService:
    """``consent`` is the deployment's consent modes; without one the service saves at once, as
    ADR 0112 shipped."""

    def __init__(self, store: MemoryStore, policy: MemoryPolicy, consent: MemoryConsent | None = None) -> None:
        self.store = store
        self.policy = policy
        self.consent = consent or MemoryConsent()

    async def applies(self, tenant_id: str, user_id: str, conversation_id: str | None) -> bool:
        return await self.store.aenabled_for(tenant_id, user_id, conversation_id)

    async def switch(self, tenant_id: str, user_id: str) -> MemorySwitch:
        """The user switch: whether memory is on, and the consent mode that applies while it is —
        read once, so the two always agree."""
        enabled, chosen = await self.store.auser_switch(tenant_id, user_id)
        return MemorySwitch(enabled=enabled, consent=self.consent.resolve(chosen))

    async def set_switch(
        self, tenant_id: str, user_id: str, *, enabled: bool | None, consent: ConsentMode | None
    ) -> MemorySwitch:
        """Change either half of the user switch, or both; ``None`` keeps that half. Raises
        :class:`ValueError` for a consent mode the deployment does not allow."""
        if consent is not None and consent not in self.consent.allowed:
            raise ValueError(f"the consent mode {consent.value!r} is not offered here")
        await self.store.aset_user_switch(tenant_id, user_id, enabled=enabled, consent=consent)
        return await self.switch(tenant_id, user_id)

    async def prepare(
        self, tenant_id: str, user_id: str, conversation_id: str | None, *, group_turn: bool
    ) -> PreparedMemory | None:
        """Load and render this user's corpus for a turn; ``None`` when memory is off for it. A
        group turn sees only the entries its owner shared, and its blocks end with a
        ``GROUP_TURN_BLOCK`` marker (ADR 0193)."""
        if not await self.applies(tenant_id, user_id, conversation_id):
            return None
        entries = await self.store.alist(tenant_id, user_id)
        if group_turn:
            entries = [entry for entry in entries if entry.shareable]
        injected = self.policy.select(entries, now_utc())
        blocks = list(self.policy.render(injected))
        if group_turn:
            blocks.append(ContextBlock(kind=GROUP_TURN_BLOCK, data=None, render=_no_text, placement="turn"))
        return PreparedMemory(entries=entries, injected=injected, blocks=blocks)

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

    async def resolve(
        self, candidates: Sequence[MemoryCandidate], existing: Sequence[MemoryEntry]
    ) -> list[MemoryCandidate]:
        """Validate, deduplicate and cap ``candidates`` against ``existing``, then pass the texts
        left through the policy's screen (ADR 0192); writes nothing.

        What comes back is what :meth:`apply` would write — a ``create`` that restates a stored
        entry has already become a ``reinforce`` of it, and a text the screen refuses is gone.
        """
        return (await self.resolution(candidates, existing)).kept

    async def resolution(self, candidates: Sequence[MemoryCandidate], existing: Sequence[MemoryEntry]) -> Screened:
        """:meth:`resolve`, with why it kept the rest nowhere: one message per reason Ragbits's own
        checks or the policy's screen gave, for the turn to show the person (ADR 0192)."""
        sifted, refusals = self._sifted(candidates, existing)
        screened = await self._passing_screen(sifted)
        return Screened(screened.kept, list(dict.fromkeys([*refusals, *screened.refusals])))

    async def screened(self, candidates: Sequence[MemoryCandidate]) -> list[MemoryCandidate]:
        """What memory may keep of ``candidates`` (ADR 0192): every reinforce, which carries no text
        of its own, and every text Ragbits's own checks and then the policy's screen pass. For an
        application that offers memories through a path of its own, such as a chat-app approval
        button, before it offers them and again before it writes them."""
        kept = [candidate for candidate in candidates if self._withheld(candidate) is None]
        return (await self._passing_screen(kept)).kept

    def _sifted(
        self, candidates: Sequence[MemoryCandidate], existing: Sequence[MemoryEntry]
    ) -> tuple[list[MemoryCandidate], list[str]]:
        """Ragbits's own checks, validation, deduplication and the cap: everything :meth:`resolve`
        decides without the policy's screen, and the person's message for each text Ragbits's checks
        withhold. Blank text is the extractor's slip rather than anything the person said, so it
        goes unreported."""
        proposed: list[MemoryCandidate] = []
        refusals: list[str] = []
        seen: set[tuple[str, str, str]] = set()
        for candidate in candidates:
            if len(proposed) >= self.policy.max_candidates_per_turn:
                break
            found = self._withheld(candidate)
            if found is not None:
                if found.reason is not WithheldReason.BLANK:
                    refusals.append(found.message)
                continue
            reason = self.policy.validate(candidate, existing)
            if reason is not None:
                logger.info("[memory] rejected candidate: %s", reason)
                continue
            resolved = self.policy.deduplicate(candidate, existing)
            if resolved is None:
                continue
            identity = candidate_identity(resolved.action, resolved.target_id, resolved.content)
            if identity not in seen:
                seen.add(identity)
                proposed.append(resolved)
        return proposed, refusals

    async def _passing_screen(self, candidates: Sequence[MemoryCandidate]) -> Screened:
        """``candidates`` without the texts the policy's screen refuses, each judged concurrently,
        with the screen's messages; without any text at all when the screen cannot judge them.
        Logged by count, never by text."""
        texts = [index for index, candidate in enumerate(candidates) if candidate.action != "reinforce"]
        try:
            verdicts = await asyncio.gather(*(self.policy.screen(candidates[index].content) for index in texts))
        except MemoryScreenUnavailable:
            logger.warning("[memory] the memory screen is unavailable; %d candidate(s) dropped", len(texts))
            reinforces = [candidate for candidate in candidates if candidate.action == "reinforce"]
            return Screened(reinforces, [MEMORY_SCREEN_UNAVAILABLE] if texts else [])
        refused = {index: verdict for index, verdict in zip(texts, verdicts, strict=True) if verdict is not None}
        if refused:
            logger.info("[memory] %d candidate(s) refused by the memory screen", len(refused))
        kept = [candidate for index, candidate in enumerate(candidates) if index not in refused]
        return Screened(kept, list(refused.values()))

    async def apply(
        self, turn: MemoryTurn, candidates: Sequence[MemoryCandidate], existing: Sequence[MemoryEntry]
    ) -> list[SavedMemory]:
        """Persist resolved candidates through the policy; what the user should be shown. A
        candidate whose written text the store withholds (ADR 0192) is dropped, and the rest are
        written."""
        saved: list[SavedMemory] = []
        for candidate in candidates:
            try:
                outcome = await self.policy.persist(self.store, turn, candidate, existing)
            except MemoryWithheld as withheld:
                logger.info("[memory] withheld at the store: %s", withheld.withheld.reason.value)
                continue
            if outcome is not None:
                saved.append(outcome)
        return saved

    async def remember(
        self,
        turn: MemoryTurn,
        existing: Sequence[MemoryEntry],
        candidates: Sequence[MemoryCandidate] | None = None,
    ) -> list[SavedMemory]:
        """Run the policy over one turn and save at once: extract, :meth:`resolve`, :meth:`apply`.

        ``candidates`` are what :meth:`extract` already returned for this turn; without them the
        turn is extracted here. Whether memory applies is checked again either way, so a user who
        switched it off while the turn ran gets nothing written. The consent mode is the caller's
        business — :meth:`settle` is the mode-aware entry point.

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
            return await self.apply(turn, await self.resolve(candidates, existing), existing)
        except Exception:
            logger.exception("[memory] turn contributed no memories")
            return []

    async def settle(
        self,
        turn: MemoryTurn,
        existing: Sequence[MemoryEntry],
        candidates: Sequence[MemoryCandidate] | None = None,
    ) -> TurnMemories:
        """What ``after_commit`` calls: one turn's candidates handled by the user's consent mode.

        ``auto`` saves them; ``ask`` applies the reinforces (a counter, no text) and stores the
        rest as proposals the user saves or dismisses later. Never raises, like :meth:`remember`.
        """
        try:
            if not turn.user_text.strip():
                return TurnMemories()
            if not await self.applies(turn.tenant_id, turn.user_id, turn.conversation_id):
                return TurnMemories()
            switch = await self.switch(turn.tenant_id, turn.user_id)
            if not switch.enabled:
                # Switched off after the check above: the newer answer wins.
                return TurnMemories()
            if candidates is None:
                candidates = await self.extract(turn, existing)
            resolution = await self.resolution(candidates, existing)
            if switch.consent is ConsentMode.AUTO:
                saved = await self.apply(turn, resolution.kept, existing)
                return TurnMemories(saved=saved, withheld=resolution.refusals)
            reinforces = [candidate for candidate in resolution.kept if candidate.action == "reinforce"]
            waiting = [candidate for candidate in resolution.kept if candidate.action != "reinforce"]
            await self.apply(turn, reinforces, existing)
            return TurnMemories(proposed=await self.hold(turn, waiting), withheld=resolution.refusals)
        except Exception:
            logger.exception("[memory] turn contributed no memories")
            return TurnMemories()

    async def hold(self, turn: MemoryTurn, candidates: Sequence[MemoryCandidate]) -> list[MemoryProposal]:
        """Store resolved candidates as proposals that lapse after the policy's TTL."""
        if not candidates:
            return []
        return await self.store.aadd_proposals(
            turn.tenant_id,
            turn.user_id,
            turn.conversation_id,
            candidates,
            expires_at=now_utc() + timedelta(days=self.policy.proposal_ttl_days),
            max_pending=self.policy.max_pending_per_user,
        )

    async def save_proposal(self, tenant_id: str, user_id: str, proposal_id: str) -> SavedMemory | None:
        """Save one of the user's proposals against the corpus as it is now.

        The proposal is claimed first, so a second save waits its turn, and released when the save
        is refused or fails, so it keeps waiting — unless a "Delete all" or an erasure removed it
        meanwhile.

        Raises :class:`LookupError` when the proposal is missing, lapsed or someone else's;
        :class:`MemoryProposalBusy` while another save holds it; :class:`MemoryProposalGone` (and
        drops it) when it can never be saved; and
        :class:`MemoryRefused` (and keeps it) when memory is off for the user or the proposal's
        conversation, or the corpus is full. Every message is written for the user. Returns
        ``None`` when the save only reinforced an entry already stored.
        """
        proposal = await self.store.aclaim_proposal(tenant_id, user_id, proposal_id)
        if proposal is None:
            raise LookupError(proposal_id)
        try:
            saved = await self._save(proposal)
        except MemoryProposalGone:
            await self.store.afinish_proposal(tenant_id, user_id, proposal_id)
            raise
        except BaseException:
            await self.store.arelease_proposal(tenant_id, user_id, proposal_id)
            raise
        # The entry and the proposal are two writes, because the policy's ``persist`` is the
        # application's to override. Should this one fail after the entry landed, the proposal
        # can be claimed again once its claim lapses (CLAIM_LEASE). A retry may reinforce an
        # existing entry, but custom persistence need not deduplicate it.
        await self.store.afinish_proposal(tenant_id, user_id, proposal_id)
        return saved

    async def _save(self, proposal: MemoryProposal) -> SavedMemory | None:
        """Write a claimed proposal, or raise why it cannot be written (see :meth:`save_proposal`)."""
        tenant_id, user_id = proposal.tenant_id, proposal.user_id
        enabled, conversation_off = await self.store.aswitches(tenant_id, user_id, proposal.conversation_id)
        if not enabled:
            raise MemoryRefused(MEMORY_OFF)
        if conversation_off:
            raise MemoryRefused(MEMORY_OFF_IN_CONVERSATION)
        existing = await self.store.alist(tenant_id, user_id)
        candidate = proposal.candidate
        if candidate.action == "update" and candidate.target_id not in {entry.id for entry in existing}:
            raise MemoryProposalGone(MEMORY_UPDATE_TARGET_GONE)
        resolved, _ = self._sifted([candidate], existing)
        if not resolved:
            raise MemoryProposalGone(MEMORY_PROPOSAL_UNSAVABLE)
        if resolved[0].action != "reinforce":
            refusal = await self._judged(resolved[0].content)
            if refusal is not None:
                raise MemoryProposalGone(refusal)
        turn = MemoryTurn(tenant_id, user_id, proposal.conversation_id, "")
        try:
            saved = await self.policy.persist(self.store, turn, resolved[0], existing)
        except MemoryWithheld as withheld:
            raise MemoryProposalGone(str(withheld)) from withheld
        if saved is not None or resolved[0].action == "reinforce":
            return saved
        if resolved[0].action == "update":
            # The entry was deleted between the read above and the write.
            raise MemoryProposalGone(MEMORY_UPDATE_TARGET_GONE)
        # The policy refuses a create it cannot fit and reports it as nothing written.
        raise MemoryRefused(MEMORY_FULL)

    async def dismiss_proposal(self, tenant_id: str, user_id: str, proposal_id: str) -> None:
        """Drop one of the user's proposals. Raises :class:`LookupError` when it is missing, lapsed
        or someone else's, and :class:`MemoryProposalBusy` while a save holds it."""
        if not await self.store.adrop_proposal(tenant_id, user_id, proposal_id):
            raise LookupError(proposal_id)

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
            resolved = await self.resolve(candidates, existing)
            for reinforce in (candidate for candidate in resolved if candidate.action == "reinforce"):
                await self.policy.persist(self.store, turn, reinforce, existing)
            return [candidate for candidate in resolved if candidate.action != "reinforce"]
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

    def _withheld(self, candidate: MemoryCandidate) -> Withheld | None:
        """Why Ragbits's own checks withhold ``candidate``'s text, or ``None`` (ADR 0192); logged by
        reason and pattern, never by its text. A reinforce carries no text and passes."""
        if candidate.action == "reinforce":
            return None
        found = withheld(candidate.content)
        if found is not None:
            logger.info("[memory] withheld candidate: %s %s", found.reason.value, ",".join(found.patterns))
        return found

    async def admit_typed_text(self, content: str) -> None:
        """Check text a person typed in the panel before it is stored (ADR 0192): Ragbits's own checks
        first, then the policy's screen.

        Raises :class:`MemoryWithheld` for a text Ragbits's checks withhold, and
        :class:`MemoryRefused` with the screen's message when it refuses the text, or with
        ``MEMORY_SCREEN_UNAVAILABLE`` when it cannot judge it.
        """
        found = withheld(content)
        if found is not None:
            raise MemoryWithheld(found)
        refusal = await self._judged(content)
        if refusal is not None:
            logger.info("[memory] typed text refused by the memory screen")
            raise MemoryRefused(refusal)

    async def _judged(self, content: str) -> str | None:
        """The policy screen's message refusing ``content``, or ``None`` to keep it. Raises
        :class:`MemoryRefused` when the screen cannot judge it, so nothing is written and the
        person may try again."""
        try:
            return await self.policy.screen(content)
        except MemoryScreenUnavailable as unavailable:
            logger.warning("[memory] the memory screen is unavailable; a save was refused")
            raise MemoryRefused(MEMORY_SCREEN_UNAVAILABLE) from unavailable

    async def create_note(self, tenant_id: str, user_id: str, content: str, memory_type: MemoryType) -> MemoryEntry:
        """Store an entry the user typed by hand, once :meth:`admit_typed_text` lets it through.
        Skips the policy's validation beyond what the request schema enforces — this is the
        user's own text — but not the cap: storage is finite regardless of who wrote it. Raises
        :class:`MemoryRefused` when it is full or the text is refused."""
        await self.admit_typed_text(content)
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
