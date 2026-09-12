"""redb store for user memories. This extension owns the ``memory/*`` tables.

Three tables, keyed by **owner**, never by conversation:

* ``memory/entries`` ``(tenant_id, user_id, memory_id)`` — the corpus. ``content`` is stored as
  ciphertext through the :class:`~rb2.memory.cipher.MemoryCipher` and decrypted only into a
  :class:`~rb2.memory.model.MemoryEntry`; nothing in this module matches on it, which is
  affordable because a corpus is tens of entries, not thousands.
* ``memory/user_switch`` ``(tenant_id, user_id)`` — the user's own on/off. Absent means on.
* ``memory/conversation_switch`` ``(tenant_id, conversation_id)`` — a per-conversation opt-out,
  stamped with the user who set it. Absent means not disabled.

Every read and every write names the owner in its key, so a caller holding only an entry id
can never reach another user's row — the owner scoping is structural, not a ``WHERE`` clause.
A conversation's erasure leaves the corpus alone (a memory outlives the turn that produced it;
the panel shows "source deleted" instead) and drops that conversation's switch row; a tenant's
erasure sweeps all three tables.
"""

from __future__ import annotations

import uuid
from dataclasses import asdict
from datetime import datetime

from rb2.core.store import owned_by
from rb2.history.tables import CONVERSATIONS, now_utc
from rb2.ext.record import CONVERSATIONS, now_utc, owned_by

from .cipher import MemoryCipher
from .model import MemoryEntry, MemoryLayer, MemoryProvenance, MemoryType

#: The extension id — durable, spelled once (ADR 0020): the entry point, ``Extension.id`` and
#: the storage module handle all read it.
EXTENSION_ID = "memory"
MEMORY_MODULE = ModuleHandle(EXTENSION_ID)

# -> {type, layer, content: bytes (ciphertext), provenance, source_conversation_id, confidence,
#     use_count, last_used_at, reinforce_count, last_reinforced_at, valid_from, valid_until,
#     created_at, updated_at}
ENTRIES = MEMORY_MODULE.table("entries", key=("tenant_id", "user_id", "memory_id"))
# -> {enabled, updated_at}
USER_SWITCH = MEMORY_MODULE.table("user_switch", key=("tenant_id", "user_id"))
# -> {user_id, disabled, updated_at}
CONVERSATION_SWITCH = MEMORY_MODULE.table("conversation_switch", key=("tenant_id", "conversation_id"))

SCHEMA = Schema(version=1, tables=[ENTRIES, USER_SWITCH, CONVERSATION_SWITCH])


def erase_conversation(view: WriteView, tenant_id: str, conversation_id: str) -> dict[str, int]:
    """The extension's ``on_erase`` hook. The corpus survives: a memory is the user's, not the
    conversation's, and deleting what a user asked to remember because they cleared one chat
    would be surprising. Only the conversation's own switch row goes."""
    return {CONVERSATION_SWITCH.name: int(view.delete(CONVERSATION_SWITCH, (tenant_id, conversation_id)))}


def erase_tenant(view: WriteView, tenant_id: str) -> dict[str, int]:
    """The extension's ``on_tenant_erase`` hook: every memory row of one tenant."""
    return {table.name: view.delete_prefix(table, tenant_id) for table in (ENTRIES, USER_SWITCH, CONVERSATION_SWITCH)}


class MemoryStore:
    """Takes the app's :class:`rb2.db.Database` and the cipher; the ``a*`` methods are the async
    surface the routes and hooks use, the ``*_in`` methods take an open view for callers that
    already hold one (``in_commit``)."""

    def __init__(self, db: Database, cipher: MemoryCipher) -> None:
        self.db = db
        self.cipher = cipher

    # --- row <-> entry ----------------------------------------------------------------------------

    def _entry(self, tenant_id: str, user_id: str, memory_id: str, row: dict) -> MemoryEntry:
        content = self.cipher.decrypt(row["content"], tenant_id=tenant_id, user_id=user_id).decode("utf-8")
        return MemoryEntry(
            id=memory_id,
            tenant_id=tenant_id,
            user_id=user_id,
            type=MemoryType(row["type"]),
            layer=MemoryLayer(row["layer"]),
            content=content,
            provenance=MemoryProvenance(row["provenance"]),
            source_conversation_id=row.get("source_conversation_id"),
            confidence=float(row.get("confidence", 1.0)),
            use_count=int(row.get("use_count", 0)),
            last_used_at=row["last_used_at"],
            reinforce_count=int(row.get("reinforce_count", 0)),
            last_reinforced_at=row.get("last_reinforced_at"),
            valid_from=row["valid_from"],
            valid_until=row.get("valid_until"),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def _sealed(self, tenant_id: str, user_id: str, content: str) -> bytes:
        return self.cipher.encrypt(content.encode("utf-8"), tenant_id=tenant_id, user_id=user_id)

    # --- reads ------------------------------------------------------------------------------------

    def list_in(self, view: ReadView, tenant_id: str, user_id: str) -> list[MemoryEntry]:
        """Every entry of one user, newest first."""
        entries = [
            self._entry(tenant_id, user_id, key[2], row) for key, row in view.prefix(ENTRIES, tenant_id, user_id)
        ]
        entries.sort(key=lambda e: (e.created_at, e.id), reverse=True)
        return entries

    def get_in(self, view: ReadView, tenant_id: str, user_id: str, memory_id: str) -> MemoryEntry | None:
        row = view.get(ENTRIES, (tenant_id, user_id, memory_id))
        return None if row is None else self._entry(tenant_id, user_id, memory_id, row)

    def enabled_for_in(self, view: ReadView, tenant_id: str, user_id: str, conversation_id: str | None) -> bool:
        """Whether memory applies to this user and conversation: the user switch (absent = on)
        and, when a conversation is named, its switch (absent = not disabled). A conversation
        switch set by somebody else does not count — only its own stamped user can have set it."""
        switch = view.get(USER_SWITCH, (tenant_id, user_id))
        if switch is not None and not switch.get("enabled", True):
            return False
        if conversation_id is None:
            return True
        row = view.get(CONVERSATION_SWITCH, (tenant_id, conversation_id))
        return not (row is not None and row.get("disabled") and row.get("user_id") == user_id)

    def user_enabled_in(self, view: ReadView, tenant_id: str, user_id: str) -> bool:
        switch = view.get(USER_SWITCH, (tenant_id, user_id))
        return True if switch is None else bool(switch.get("enabled", True))

    def conversation_disabled_in(self, view: ReadView, tenant_id: str, user_id: str, conversation_id: str) -> bool:
        row = view.get(CONVERSATION_SWITCH, (tenant_id, conversation_id))
        return bool(row is not None and row.get("disabled") and row.get("user_id") == user_id)

    @staticmethod
    def live_conversations_in(view: ReadView, tenant_id: str, user_id: str, conversation_ids: set[str]) -> set[str]:
        """Which of these source conversations still exist and are the user's — what the panel's
        "source deleted" chip is computed from, in one pass rather than one read per entry."""
        alive: set[str] = set()
        for conversation_id in conversation_ids:
            row = view.get(CONVERSATIONS, (tenant_id, conversation_id))
            if row is not None and row.get("status") != "deleted" and row.get("user_id") == user_id:
                alive.add(conversation_id)
        return alive

    # --- writes -----------------------------------------------------------------------------------

    def import_entry_in(self, txn: WriteView, entry: MemoryEntry) -> bool:
        """Import a historical entry without changing its identity or telemetry.

        Existing IDs are left untouched, including edits made after an earlier import.
        The caller verifies the source owner and commits its migration marker in the
        same transaction. Content always passes through the configured cipher.
        """
        if not entry.tenant_id or not entry.user_id or not entry.id:
            raise ValueError("Memory import requires a tenant, owner and entry ID")
        key = (entry.tenant_id, entry.user_id, entry.id)
        if txn.get(ENTRIES, key) is not None:
            return False
        row = asdict(entry)
        for field in ("id", "tenant_id", "user_id"):
            row.pop(field)
        row.update(
            type=entry.type.value,
            layer=entry.layer.value,
            provenance=entry.provenance.value,
            content=self._sealed(entry.tenant_id, entry.user_id, entry.content),
        )
        txn.put(ENTRIES, key, row)
        return True

    def create_in(
        self,
        txn: WriteView,
        tenant_id: str,
        user_id: str,
        *,
        content: str,
        memory_type: MemoryType,
        layer: MemoryLayer,
        provenance: MemoryProvenance,
        source_conversation_id: str | None = None,
        confidence: float = 1.0,
        now: datetime | None = None,
    ) -> MemoryEntry:
        now = now or now_utc()
        memory_id = uuid.uuid4().hex
        txn.put(
            ENTRIES,
            (tenant_id, user_id, memory_id),
            {
                "type": memory_type.value,
                "layer": layer.value,
                "content": self._sealed(tenant_id, user_id, content),
                "provenance": provenance.value,
                "source_conversation_id": source_conversation_id,
                "confidence": float(confidence),
                "use_count": 0,
                "last_used_at": now,
                "reinforce_count": 0,
                "last_reinforced_at": None,
                "valid_from": now,
                "valid_until": None,
                "created_at": now,
                "updated_at": now,
            },
        )
        entry = self.get_in(txn, tenant_id, user_id, memory_id)
        assert entry is not None
        return entry

    def update_in(
        self,
        txn: WriteView,
        tenant_id: str,
        user_id: str,
        memory_id: str,
        *,
        content: str | None = None,
        memory_type: MemoryType | None = None,
        confidence: float | None = None,
        reauthor: bool = False,
    ) -> MemoryEntry | None:
        """Overwrite fields in place. ``reauthor`` with new ``content`` flips the entry to
        ``user_edit`` / ``explicit``: text the user rewrote by hand is theirs, and the prompt
        rendering partitions on provenance, so it must stop being rendered as inferred."""
        row = txn.get(ENTRIES, (tenant_id, user_id, memory_id))
        if row is None:
            return None
        if content is not None:
            row["content"] = self._sealed(tenant_id, user_id, content)
            if reauthor:
                row["provenance"] = MemoryProvenance.USER_EDIT.value
                row["layer"] = MemoryLayer.EXPLICIT.value
        if memory_type is not None:
            row["type"] = memory_type.value
        if confidence is not None:
            row["confidence"] = float(confidence)
        row["updated_at"] = now_utc()
        txn.put(ENTRIES, (tenant_id, user_id, memory_id), row)
        return self._entry(tenant_id, user_id, memory_id, row)

    def reinforce_in(self, txn: WriteView, tenant_id: str, user_id: str, memory_id: str) -> MemoryEntry | None:
        row = txn.get(ENTRIES, (tenant_id, user_id, memory_id))
        if row is None:
            return None
        now = now_utc()
        row["reinforce_count"] = int(row.get("reinforce_count", 0)) + 1
        row["last_reinforced_at"] = now
        row["updated_at"] = now
        txn.put(ENTRIES, (tenant_id, user_id, memory_id), row)
        return self._entry(tenant_id, user_id, memory_id, row)

    @staticmethod
    def record_use_in(txn: WriteView, tenant_id: str, user_id: str, memory_ids: list[str]) -> None:
        """Injection telemetry for the entries that entered a prompt. Cheap, own-namespace, and
        run inside the turn transaction (``in_commit``) so it lands with the turn and needs no
        detached task."""
        now = now_utc()
        for memory_id in memory_ids:
            row = txn.get(ENTRIES, (tenant_id, user_id, memory_id))
            if row is None:
                continue
            row["use_count"] = int(row.get("use_count", 0)) + 1
            row["last_used_at"] = now
            txn.put(ENTRIES, (tenant_id, user_id, memory_id), row)

    @staticmethod
    def delete_in(txn: WriteView, tenant_id: str, user_id: str, memory_id: str) -> bool:
        return txn.delete(ENTRIES, (tenant_id, user_id, memory_id))

    @staticmethod
    def delete_all_in(txn: WriteView, tenant_id: str, user_id: str) -> int:
        return txn.delete_prefix(ENTRIES, tenant_id, user_id)

    def evict_to_cap_in(self, txn: WriteView, tenant_id: str, user_id: str, max_entries: int) -> int:
        """Drop least-reinforced (then oldest) entries until the corpus fits ``max_entries``."""
        entries = self.list_in(txn, tenant_id, user_id)
        overflow = len(entries) - max_entries
        if overflow <= 0:
            return 0
        victims = sorted(entries, key=lambda e: (e.reinforce_count, e.created_at))[:overflow]
        for victim in victims:
            txn.delete(ENTRIES, (tenant_id, user_id, victim.id))
        return len(victims)

    @staticmethod
    def set_user_enabled_in(txn: WriteView, tenant_id: str, user_id: str, enabled: bool) -> None:
        txn.put(USER_SWITCH, (tenant_id, user_id), {"enabled": bool(enabled), "updated_at": now_utc()})

    @staticmethod
    def set_conversation_disabled_in(
        txn: WriteView, tenant_id: str, user_id: str, conversation_id: str, disabled: bool, *, allow_null_owner: bool
    ) -> bool:
        """Set a conversation's switch, owner-scoped. A conversation that exists and is not the
        caller's stores nothing (the route 404s, not-found and not-yours reading the same). One
        that does not exist yet *is* accepted: the registry row lands with the first turn, and a
        user switching memory off in a brand-new chat must have somewhere to write to. The row
        is stamped with the user, and the turn path honours it only for that user."""
        row = txn.get(CONVERSATIONS, (tenant_id, conversation_id))
        if row is not None and (
            row.get("status") == "deleted"
            or not owned_by(row.get("user_id"), user_id, allow_null_owner=allow_null_owner)
        ):
            return False
        existing = txn.get(CONVERSATION_SWITCH, (tenant_id, conversation_id))
        if existing is not None and existing.get("user_id") != user_id and row is None:
            # Somebody else claimed the switch of an id that has no conversation yet; the id is
            # theirs to create, not this caller's to configure.
            return False
        txn.put(
            CONVERSATION_SWITCH,
            (tenant_id, conversation_id),
            {"user_id": user_id, "disabled": bool(disabled), "updated_at": now_utc()},
        )
        return True

    # --- async surface ----------------------------------------------------------------------------

    def _ctx(self, tenant_id: str, conversation_id: str | None = None) -> Context:
        return Context(tenant_id, conversation_id)

    async def alist(self, tenant_id: str, user_id: str) -> list[MemoryEntry]:
        return await self.db.aread(lambda view: self.list_in(view, tenant_id, user_id))

    async def aget(self, tenant_id: str, user_id: str, memory_id: str) -> MemoryEntry | None:
        return await self.db.aread(lambda view: self.get_in(view, tenant_id, user_id, memory_id))

    async def aenabled_for(self, tenant_id: str, user_id: str, conversation_id: str | None) -> bool:
        return await self.db.aread(lambda view: self.enabled_for_in(view, tenant_id, user_id, conversation_id))

    async def auser_enabled(self, tenant_id: str, user_id: str) -> bool:
        return await self.db.aread(lambda view: self.user_enabled_in(view, tenant_id, user_id))

    async def aconversation_disabled(self, tenant_id: str, user_id: str, conversation_id: str) -> bool:
        return await self.db.aread(
            lambda view: self.conversation_disabled_in(view, tenant_id, user_id, conversation_id)
        )

    async def alive_conversations(self, tenant_id: str, user_id: str, conversation_ids: set[str]) -> set[str]:
        if not conversation_ids:
            return set()
        return await self.db.aread(lambda view: self.live_conversations_in(view, tenant_id, user_id, conversation_ids))

    async def acreate(self, tenant_id: str, user_id: str, **fields) -> MemoryEntry:
        source = fields.get("source_conversation_id")
        return await self.db.awrite(
            lambda txn: self.create_in(txn, tenant_id, user_id, **fields),
            MEMORY_MODULE.module_id,
            replicate=self._ctx(tenant_id, source),
        )

    async def aupdate(self, tenant_id: str, user_id: str, memory_id: str, **fields) -> MemoryEntry | None:
        return await self.db.awrite(
            lambda txn: self.update_in(txn, tenant_id, user_id, memory_id, **fields),
            MEMORY_MODULE.module_id,
            replicate=self._ctx(tenant_id),
        )

    async def areinforce(self, tenant_id: str, user_id: str, memory_id: str) -> MemoryEntry | None:
        return await self.db.awrite(
            lambda txn: self.reinforce_in(txn, tenant_id, user_id, memory_id),
            MEMORY_MODULE.module_id,
            replicate=self._ctx(tenant_id),
        )

    async def adelete(self, tenant_id: str, user_id: str, memory_id: str) -> bool:
        return await self.db.awrite(
            lambda txn: self.delete_in(txn, tenant_id, user_id, memory_id),
            MEMORY_MODULE.module_id,
            replicate=self._ctx(tenant_id),
        )

    async def adelete_all(self, tenant_id: str, user_id: str) -> int:
        return await self.db.awrite(
            lambda txn: self.delete_all_in(txn, tenant_id, user_id),
            MEMORY_MODULE.module_id,
            replicate=self._ctx(tenant_id),
        )

    async def aevict_to_cap(self, tenant_id: str, user_id: str, max_entries: int) -> int:
        return await self.db.awrite(
            lambda txn: self.evict_to_cap_in(txn, tenant_id, user_id, max_entries),
            MEMORY_MODULE.module_id,
            replicate=self._ctx(tenant_id),
        )

    async def aset_user_enabled(self, tenant_id: str, user_id: str, enabled: bool) -> None:
        await self.db.awrite(
            lambda txn: self.set_user_enabled_in(txn, tenant_id, user_id, enabled),
            MEMORY_MODULE.module_id,
            replicate=self._ctx(tenant_id),
        )

    async def aset_conversation_disabled(
        self, tenant_id: str, user_id: str, conversation_id: str, disabled: bool, *, allow_null_owner: bool
    ) -> bool:
        return await self.db.awrite(
            lambda txn: self.set_conversation_disabled_in(
                txn, tenant_id, user_id, conversation_id, disabled, allow_null_owner=allow_null_owner
            ),
            MEMORY_MODULE.module_id,
            replicate=self._ctx(tenant_id, conversation_id),
        )


__all__ = [
    "CONVERSATION_SWITCH",
    "ENTRIES",
    "EXTENSION_ID",
    "MEMORY_MODULE",
    "SCHEMA",
    "USER_SWITCH",
    "MemoryStore",
    "erase_conversation",
    "erase_tenant",
]
