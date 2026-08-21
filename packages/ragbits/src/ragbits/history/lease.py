"""The conversation lease: the instance's side of @nb/adr/0032's write-ownership rule.

Exactly one instance may append to a conversation. The aggregate holds, per conversation,
``owner_instance``, ``lease_generation``, ``lease_until`` and ``last_replicated_seq``, and refuses
any append whose generation is not the current one. This module is what the drain (:mod:`.drain`)
asks for the generation it stamps on an envelope, and it is where the lease is taken, renewed,
contested and given back:

- **Taking ownership is a conditional write the aggregate makes**, not the instance:
  ``POST /ragbits/aggregate/leases`` grants a fresh generation when the conversation has no owner
  or the owner's lease lapsed, renews under the same generation when the caller already owns it,
  and answers ``409`` naming the owner otherwise. The instance never computes a generation; it
  repeats what it was granted.
- **The lease is taken at ship time, per conversation, and renewed while turns keep shipping.**
  A held lease is cached with its ``lease_until``; the next envelope for that conversation re-uses
  the generation until less than half the TTL remains, then renews on the way. A conversation
  that stops producing turns lets its lease lapse on its own — nothing keeps a quiet
  conversation's lease alive — which is what makes a handover after a stickiness miss cost at
  most one TTL (:data:`DEFAULT_LEASE_TTL_S`), not a wait on the previous owner.
- **A lease another instance holds is waited out, then contested.** The turn is already committed
  locally, so the drain keeps its row and retries; once the owner's TTL lapses the next acquire is
  the takeover and the turn ships under the new generation. The wait is bounded by
  :data:`CONTEST_GIVE_UP_S`: an owner that keeps renewing is a live concurrent writer, the case
  @nb/adr/0032 resolves by fencing, so after that the turn ships under the generation this instance
  last held (the pre-lease generation if it never held one), the aggregate answers ``stale_lease``,
  and the drain drops and logs it — the discarded append 0032 names as the honest price.
- **A planned shutdown releases every lease it holds** once the shutdown drain has run — the
  previous owner "has finished replicating" — so the instance that inherits the conversation
  need not wait out the TTL. A crash holds nothing back: the TTL expires by itself.

The launcher's ``last_replicated_seq`` bookkeeping and what a new owner reads up to it are the
read side of 0032 (local-first reads), not this module's concern.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .drain import AggregateClient

logger = logging.getLogger(__name__)

#: The generation an envelope carries before any lease exists for its conversation (@nb/adr/0037).
PRE_LEASE_GENERATION = 0
#: How long one grant lasts unless renewed — the launcher's default, asked for explicitly so both
#: sides agree; long enough that a drain under @nb/adr/0035's 60 s retry ceiling keeps it.
DEFAULT_LEASE_TTL_S = 120
#: How long the drain waits on a lease another instance keeps renewing before it ships the turn
#: anyway and lets the aggregate fence it (@nb/adr/0032). A dead owner's lease lapses long before
#: this; only a live concurrent writer reaches it.
CONTEST_GIVE_UP_S = 300.0


@dataclass
class Lease:
    """What the aggregate granted this instance for one conversation."""

    generation: int
    until: float  # unix seconds, the launcher's clock

    def needs_renewal(self, ttl_s: float, now: float) -> bool:
        return self.until - now < ttl_s / 2


@dataclass
class Contest:
    """A lease another instance holds, and how long this drain has been waiting on it."""

    owner: str
    since: float
    last_held: int = PRE_LEASE_GENERATION
    logged: bool = False


class NoLeases:
    """The seam's null object: no aggregate lease is ever taken, every envelope is pre-lease
    (a backfill's shape, @nb/adr/0037). What a drain uses without a lease keeper."""

    async def generation_for(self, tenant: str, conversation_id: str | None) -> int | None:
        return PRE_LEASE_GENERATION

    async def release_all(self) -> None:
        return None


class ConversationLeases:
    """The lease keeper the drain stamps generations through. One per drain; not thread-safe,
    which is fine — the drain serialises its batches under one lock."""

    def __init__(self, client: AggregateClient, instance_id: str, *, ttl_s: int = DEFAULT_LEASE_TTL_S) -> None:
        self.client = client
        self.instance_id = instance_id
        self.ttl_s = ttl_s
        self._held: dict[tuple[str, str], Lease] = {}
        self._contested: dict[tuple[str, str], Contest] = {}

    # -- the seam ------------------------------------------------------------------------------

    async def generation_for(self, tenant: str, conversation_id: str | None) -> int | None:
        """The generation to stamp on an envelope of this conversation, acquiring or renewing the
        lease as needed. ``None`` means another instance holds it and the turn must wait (the
        drain keeps the row). A conversation-less envelope has no lease and gets the pre-lease
        generation — the aggregate skips the check for it (@nb/adr/0037)."""
        if conversation_id is None:
            return PRE_LEASE_GENERATION
        key = (tenant, conversation_id)
        now = time.time()
        lease = self._held.get(key)
        if lease is not None and not lease.needs_renewal(self.ttl_s, now):
            return lease.generation
        outcome = await self.client.acquire_lease(tenant, conversation_id, self.instance_id, ttl_s=self.ttl_s)
        if outcome.get("granted"):
            granted = Lease(generation=int(outcome["lease_generation"]), until=float(outcome["lease_until"]))
            self._held[key] = granted
            contest = self._contested.pop(key, None)
            if lease is None or lease.generation != granted.generation:
                logger.info(
                    "lease on conversation %s of tenant %s %s at generation %s",
                    conversation_id,
                    tenant,
                    "taken over" if contest is not None or lease is not None else "taken",
                    granted.generation,
                )
            return granted.generation
        # Held by someone else. Whatever we held is stale now; remember its generation for the
        # fenced ship if the contest outlasts the wait.
        owner = str(outcome.get("owner_instance") or "?")
        contest = self._contested.get(key)
        if contest is None:
            contest = Contest(owner=owner, since=now, last_held=lease.generation if lease else PRE_LEASE_GENERATION)
            self._contested[key] = contest
        self._held.pop(key, None)
        if now - contest.since >= CONTEST_GIVE_UP_S:
            logger.warning(
                "conversation %s of tenant %s has been held by %s for %.0fs; shipping under generation %s "
                "for the aggregate to fence",
                conversation_id,
                tenant,
                owner,
                now - contest.since,
                contest.last_held,
            )
            return contest.last_held
        if not contest.logged:
            logger.info(
                "conversation %s of tenant %s is held by %s until %s; its turns wait for the lease",
                conversation_id,
                tenant,
                owner,
                outcome.get("lease_until"),
            )
            contest.logged = True
        return None

    # -- giving the lease back -------------------------------------------------------------------

    async def release(self, tenant: str, conversation_id: str) -> None:
        """Give one lease up early; releasing a lease this instance does not hold is a no-op on
        both sides."""
        key = (tenant, conversation_id)
        if self._held.pop(key, None) is None:
            return
        await self.client.release_lease(tenant, conversation_id, self.instance_id)

    async def release_all(self) -> None:
        """The planned-shutdown release: every lease still held, best-effort — an aggregate that
        is down at this point has already cost the shutdown drain its deadline, and the TTL
        covers what this cannot."""
        for tenant, conversation_id in list(self._held):
            try:
                await self.release(tenant, conversation_id)
            except Exception as exc:  # noqa: BLE001 — shutdown must not hang on this
                logger.warning("could not release lease on conversation %s: %s", conversation_id, exc)
                self._held.pop((tenant, conversation_id), None)
