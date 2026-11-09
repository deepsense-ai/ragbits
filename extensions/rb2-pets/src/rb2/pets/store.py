"""A collection belongs to a person in a tenant, independently of their conversations."""

from collections.abc import Iterable, Sequence
from typing import Literal

from rb2.db import Context, Database, ModuleHandle, ReadView, Schema, WriteView
from rb2.ext.record import now_utc

from .catalog import PETS, Pet

MODULE = ModuleHandle("pets")
COLLECTIONS = MODULE.table("collections", key=("tenant_id", "user_id"))
PROGRESS = MODULE.table("progress", key=("tenant_id", "conversation_id", "user_id"))
SCHEMA = Schema(version=1, tables=[COLLECTIONS, PROGRESS])


def load(view: ReadView, tenant: str, user: str) -> dict:
    return view.get(COLLECTIONS, (tenant, user)) or {
        "selected": "rabbit",
        "enabled": True,
        "completed_turns": 0,
        "overrides": {},
        "earned": [],
    }


def available(row: dict, pet_id: str) -> bool:
    if pet_id == "rabbit":
        return True
    override = row.get("overrides", {}).get(pet_id)
    if override is not None:
        return override["access"] == "grant"
    return pet_id in row.get("earned", [])


def snapshot(row: dict, pets: Sequence[Pet] = PETS) -> dict:
    selected = row.get("selected", "rabbit")
    if selected not in {pet.id for pet in pets} or not available(row, selected):
        selected = "rabbit"
    return {
        "selected": selected,
        "enabled": row.get("enabled", True),
        "completed_turns": row.get("completed_turns", 0),
        "active_days": row.get("active_days", 0),
        "pets": [
            {
                **pet.wire(),
                "unlocked": available(row, pet.id),
                "earned": pet.id in row.get("earned", []),
                "access": row.get("overrides", {}).get(pet.id, {}).get("access", "automatic"),
            }
            for pet in pets
        ],
    }


def erase_conversation(view: WriteView, tenant_id: str, conversation_id: str) -> dict[str, int]:
    """Forget the conversation's counting cursor while preserving earned pets and totals."""
    return {PROGRESS.name: view.delete_prefix(PROGRESS, tenant_id, conversation_id)}


def erase_tenant(view: WriteView, tenant_id: str) -> dict[str, int]:
    """The ``on_tenant_erase`` hook: every collection and counting cursor of one tenant — both
    tables are led by tenant, so a prefix sweep each."""
    return {table.name: view.delete_prefix(table, tenant_id) for table in (COLLECTIONS, PROGRESS)}


class PetStore:
    """A person's collection over ``pets``: Ragbits's own, plus any the application added."""

    def __init__(self, db: Database, pets: Sequence[Pet] = PETS) -> None:
        self.db = db
        self.pets = tuple(pets)
        self.ids = {pet.id for pet in self.pets}

    async def read(self, tenant: str, user: str) -> dict:
        return await self.db.aread(lambda view: snapshot(load(view, tenant, user), self.pets))

    async def select(self, tenant: str, user: str, selected: str, enabled: bool) -> dict:
        def save(txn: WriteView) -> dict:
            row = load(txn, tenant, user)
            if selected not in self.ids:
                raise ValueError("Unknown pet")
            if not available(row, selected):
                raise PermissionError("This pet is locked")
            row.update(selected=selected, enabled=enabled, visibility_initialized=True)
            txn.put(COLLECTIONS, (tenant, user), row)
            return snapshot(row, self.pets)

        return await self.db.awrite(save, MODULE.module_id, replicate=Context(tenant))

    async def access(
        self, tenant: str, user: str, pet_id: str, access: Literal["grant", "revoke", "automatic"], operator: str
    ) -> dict:
        if pet_id not in self.ids:
            raise ValueError("Unknown pet")
        if pet_id == "rabbit":
            raise ValueError("The default pet is always available")

        def save(txn: WriteView) -> dict:
            row = load(txn, tenant, user)
            overrides = dict(row.get("overrides", {}))
            if access == "automatic":
                overrides.pop(pet_id, None)
            else:
                overrides[pet_id] = {"access": access, "by": operator, "at": now_utc()}
            row["overrides"] = overrides
            if not available(row, row["selected"]):
                row["selected"] = "rabbit"
            txn.put(COLLECTIONS, (tenant, user), row)
            return snapshot(row, self.pets)

        return await self.db.awrite(save, MODULE.module_id, replicate=Context(tenant))

    async def completed(self, tenant: str, user: str, conversation: str, turn_index: int) -> None:
        """Award only committed successful turns; repeated delivery of a turn is idempotent."""
        await self.db.awrite(
            lambda txn: PetStore.completed_in(txn, tenant, user, conversation, turn_index, pets=self.pets),
            MODULE.module_id,
            replicate=Context(tenant),
        )

    @staticmethod
    def completed_in(
        txn: WriteView,
        tenant: str,
        user: str,
        conversation: str,
        turn_index: int,
        achieved: Iterable[str] = (),
        pets: Sequence[Pet] = PETS,
    ) -> None:
        """:meth:`completed` inside a caller's transaction — the turn's own, through ``in_commit``.

        ``achieved`` names the pets the turn earned through the application's achievements. The
        first successful turn of a UTC day also counts an active day."""
        key = (tenant, conversation, user)
        progress = txn.get(PROGRESS, key)
        if progress is not None and progress["last_turn"] >= turn_index:
            return
        txn.put(PROGRESS, key, {"last_turn": turn_index})
        row = load(txn, tenant, user)
        row["completed_turns"] = row.get("completed_turns", 0) + 1
        today = now_utc().date().isoformat()
        if row.get("last_active_day") != today:
            row["active_days"] = row.get("active_days", 0) + 1
            row["last_active_day"] = today
        earned = set(row.get("earned", []))
        earned.update(pet.id for pet in pets if pet.earned_by(row["completed_turns"], row["active_days"]))
        earned.update(achieved)
        row["earned"] = sorted(earned)
        txn.put(COLLECTIONS, (tenant, user), row)

    async def initialize_visibility(self, tenant: str, user: str, enabled: bool) -> None:
        """Import a host's former preference once without overwriting a saved collection."""
        # Read first: after the first turn there is nothing to import, and a write transaction per
        # turn would queue every other conversation behind redb's one writer.
        if await self.db.aread(lambda view: bool(load(view, tenant, user).get("visibility_initialized"))):
            return

        def save(txn: WriteView) -> None:
            row = load(txn, tenant, user)
            if not row.get("visibility_initialized"):
                row["enabled"] = enabled
                row["visibility_initialized"] = True
                txn.put(COLLECTIONS, (tenant, user), row)

        await self.db.awrite(save, MODULE.module_id, replicate=Context(tenant))
