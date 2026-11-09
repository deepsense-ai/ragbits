"""A person's onboarding milestone: ``onboarding/user_milestones``, keyed by tenant and user.

A milestone is a fact about the person the widget must not ask them twice about — that they finished
(or dismissed) the tour. It lives on the server rather than in the browser so it follows them across
devices, and a person with no row is a first-time user: nothing is seeded. Host-local, never
replicated: it is not an analytics fact.

The ``*_in`` functions take a transaction view and open none of their own, so a caller composes them
inside one ``Database.aread`` / ``awrite`` (a nested ``begin_write`` deadlocks).
"""

from __future__ import annotations

from rb2.db import Database, ModuleHandle, ReadView, Schema, WriteView
from rb2.ext.record import now_utc

#: The extension id — the ``features`` key, the entry point and the storage module, spelled once.
EXTENSION_ID = "onboarding"
ONBOARDING_MODULE = ModuleHandle(EXTENSION_ID)

# -> {tour_completed_at}
MILESTONES = ONBOARDING_MODULE.table("user_milestones", key=("tenant_id", "user_id"), replicate=False)

SCHEMA = Schema(version=1, tables=[MILESTONES])


def tour_completed_in(view: ReadView, tenant_id: str, user_id: str) -> bool:
    row = view.get(MILESTONES, (tenant_id, user_id))
    return bool(row and row.get("tour_completed_at"))


def complete_tour_in(txn: WriteView, tenant_id: str, user_id: str) -> None:
    """Idempotent, and the *first* time is the one kept: a replay from a second device must not
    move the milestone."""
    row = dict(txn.get(MILESTONES, (tenant_id, user_id)) or {})
    if row.get("tour_completed_at"):
        return
    row["tour_completed_at"] = now_utc().isoformat()
    txn.put(MILESTONES, (tenant_id, user_id), row)


def erase_tenant(view: WriteView, tenant_id: str) -> dict[str, int]:
    """The extension's ``on_tenant_erase`` hook: every milestone of one tenant."""
    return {MILESTONES.name: view.delete_prefix(MILESTONES, tenant_id)}


class MilestoneStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def tour_completed(self, tenant_id: str, user_id: str) -> bool:
        return await self.db.aread(lambda view: tour_completed_in(view, tenant_id, user_id))

    async def complete_tour(self, tenant_id: str, user_id: str) -> None:
        await self.db.awrite(
            lambda txn: complete_tour_in(txn, tenant_id, user_id), MILESTONES.module_id, replicate=False
        )
