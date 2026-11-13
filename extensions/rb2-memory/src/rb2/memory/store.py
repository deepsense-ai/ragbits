"""redb store for user memories. This extension owns the ``memory/*`` tables.

The corpus and proposals are keyed by **owner**; conversation rows index their sources:

* ``memory/entries`` ``(tenant_id, user_id, memory_id)`` — the corpus. ``content`` is stored as
  ciphertext through the :class:`~rb2.memory.cipher.MemoryCipher` and decrypted only into a
  :class:`~rb2.memory.model.MemoryEntry`; nothing in this module matches on it, which is
  affordable because a corpus is tens of entries, not thousands.
* ``memory/user_switch`` ``(tenant_id, user_id)`` — the user's own setting: ``enabled`` and the
  consent mode they chose, if they chose one (ADR 0191). Absent means on, at the deployment default.
* ``memory/conversation_switch`` ``(tenant_id, conversation_id)`` — a per-conversation opt-out,
  stamped with the user who set it. Absent means not disabled.
* ``memory/proposals`` ``(tenant_id, user_id, proposal_id)`` — candidates waiting for the user's
  answer in ``ask`` mode, text sealed like an entry's, each with an ``expires_at``. A lapsed row
  stays on disk until a write of that user's proposals sweeps it, so every read applies
  :func:`proposal_is_live` itself. A save in progress marks its row ``claimed_at``: the row leaves
  the listings and answers "busy" to a second save or a dismissal while its lease is live. A
  claim older than :data:`CLAIM_LEASE` reads as waiting again, even if its save is still running;
  that save is then refused at its write, which checks the claim token, the lease and the user's
  memory generation in the same transaction (ADR 0278). ``memory/proposals_by_conversation``
  indexes proposals by source conversation for the per-conversation listing and the erasure.

Every read and every write names the owner in its key, so a caller holding only an entry id
can never reach another user's row — the owner scoping is structural, not a ``WHERE`` clause.
A conversation's erasure leaves the corpus alone (a memory outlives the turn that produced it;
the panel shows "source deleted" instead) and drops that conversation's switch row and the
proposals it produced; tenant erasure removes content and switches. Generation fences survive
erasure so an older acceptance cannot restore content (ADR 0278).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Final

from rb2.db import Context, Database, ModuleHandle, ReadView, Schema, WriteView
from rb2.ext.record import CONVERSATIONS, now_utc, owned_by

from .cipher import MemoryCipher
from .guard import refuse_withheld
from .model import (
    MEMORY_TTL,
    ConsentMode,
    MemoryCandidate,
    MemoryEntry,
    MemoryLayer,
    MemoryProposal,
    MemoryProposalBusy,
    MemoryProposalGone,
    MemoryProvenance,
    MemoryType,
    candidate_identity,
)

#: The extension id — durable, spelled once (ADR 0020): the entry point, ``Extension.id`` and
#: the storage module handle all read it.
EXTENSION_ID = "memory"
MEMORY_MODULE = ModuleHandle(EXTENSION_ID)

# -> {type, layer, content: bytes (ciphertext), provenance, source_conversation_id, confidence,
#     use_count, last_used_at, reinforce_count, last_reinforced_at, valid_from, valid_until,
#     created_at, updated_at, shareable}; ``shareable`` is absent on rows written before ADR 0193
ENTRIES = MEMORY_MODULE.table("entries", key=("tenant_id", "user_id", "memory_id"))
# -> {enabled, consent, updated_at}; ``consent`` is absent until the user picks a consent mode
USER_SWITCH = MEMORY_MODULE.table("user_switch", key=("tenant_id", "user_id"))
# -> {user_id, disabled, updated_at}
CONVERSATION_SWITCH = MEMORY_MODULE.table("conversation_switch", key=("tenant_id", "conversation_id"))
# -> {conversation_id, action, type, content: bytes (ciphertext), target_id, confidence, created_at,
#     expires_at, claimed_at}; ``claimed_at`` is set only while a save of the row is in progress
PROPOSALS = MEMORY_MODULE.table("proposals", key=("tenant_id", "user_id", "proposal_id"))
# (index) -> {user_id} — the per-conversation listing and the erasure. Maintained ONLY by MemoryStore.
PROPOSALS_BY_CONVERSATION = MEMORY_MODULE.table(
    "proposals_by_conversation", key=("tenant_id", "conversation_id", "proposal_id"), replicate=False
)

GENERATIONS = MEMORY_MODULE.table("generations", key=("tenant_id", "user_id"))

SCHEMA = Schema(
    version=1, tables=[ENTRIES, USER_SWITCH, CONVERSATION_SWITCH, PROPOSALS, PROPOSALS_BY_CONVERSATION, GENERATIONS]
)


def proposal_is_live(row: dict, now: datetime) -> bool:
    """Whether a proposal row has not lapsed yet. Spelled once because every read has to agree: a
    lapsed row stays on disk until a write sweeps it."""
    return row["expires_at"] > now


#: How long a claim holds a proposal; an older save may still be running.
CLAIM_LEASE: Final = timedelta(minutes=5)


def proposal_is_claimed(row: dict, now: datetime) -> bool:
    """Whether a save of this proposal row is in progress, within its lease."""
    claimed_at = row.get("claimed_at")
    return claimed_at is not None and claimed_at > now - CLAIM_LEASE


def proposal_is_waiting(row: dict, now: datetime) -> bool:
    """Whether a proposal row may be listed or claimed: live, and no save of it in progress."""
    return proposal_is_live(row, now) and not proposal_is_claimed(row, now)


def erase_conversation(view: WriteView, tenant_id: str, conversation_id: str) -> dict[str, int]:
    """The extension's ``on_erase`` hook. The corpus survives: a memory is the user's, not the
    conversation's, and deleting what a user asked to remember because they cleared one chat
    would be surprising. The conversation's own switch row goes, and so do the proposals it
    produced — drafts of the erased text the user never accepted."""
    proposals = 0
    for key, row in view.prefix(PROPOSALS_BY_CONVERSATION, tenant_id, conversation_id):
        proposals += int(view.delete(PROPOSALS, (tenant_id, row["user_id"], key[2])))
    view.delete_prefix(PROPOSALS_BY_CONVERSATION, tenant_id, conversation_id)
    return {
        CONVERSATION_SWITCH.name: int(view.delete(CONVERSATION_SWITCH, (tenant_id, conversation_id))),
        PROPOSALS.name: proposals,
    }


def erase_tenant(view: WriteView, tenant_id: str) -> dict[str, int]:
    """The extension's ``on_tenant_erase`` hook: every memory row of one tenant."""
    tables = (ENTRIES, USER_SWITCH, CONVERSATION_SWITCH, PROPOSALS, PROPOSALS_BY_CONVERSATION)
    return {table.name: view.delete_prefix(table, tenant_id) for table in tables}


class MemoryStore:
    """Takes the app's :class:`rb2.db.Database` and the cipher; the ``a*`` methods are the async
    surface the routes and hooks use, the ``*_in`` methods take an open view for callers that
    already hold one (``in_commit``)."""

    def __init__(self, db: Database, cipher: MemoryCipher) -> None:
        self.db = db
        self.cipher = cipher

    # --- row <-> entry ----------------------------------------------------------------------------

    def _entry(self, tenant_id: str, user_id: str, memory_id: str, row: dict) -> MemoryEntry:
        return MemoryEntry(
            id=memory_id,
            tenant_id=tenant_id,
            user_id=user_id,
            type=MemoryType(row["type"]),
            layer=MemoryLayer(row["layer"]),
            content=self._opened(tenant_id, user_id, row["content"]),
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
            shareable=bool(row.get("shareable", False)),
        )

    def _sealed(self, tenant_id: str, user_id: str, content: str) -> bytes:
        return self.cipher.encrypt(content.encode("utf-8"), tenant_id=tenant_id, user_id=user_id)

    def _opened(self, tenant_id: str, user_id: str, sealed: bytes) -> str:
        return self.cipher.decrypt(sealed, tenant_id=tenant_id, user_id=user_id).decode("utf-8")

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
        return self.user_switch_in(view, tenant_id, user_id)[0]

    @staticmethod
    def user_switch_in(view: ReadView, tenant_id: str, user_id: str) -> tuple[bool, ConsentMode | None]:
        """The user switch as stored: whether memory is on, and the consent mode the user chose
        (``None`` when they never chose). Read tolerantly: an unknown value reads as no choice, so
        the deployment default applies."""
        switch = view.get(USER_SWITCH, (tenant_id, user_id))
        if switch is None:
            return True, None
        stored = switch.get("consent")
        chosen = ConsentMode(stored) if stored in {mode.value for mode in ConsentMode} else None
        return bool(switch.get("enabled", True)), chosen

    def switches_in(self, view: ReadView, tenant_id: str, user_id: str, conversation_id: str) -> tuple[bool, bool]:
        """Both switches in one read: whether the user has memory on, and whether this conversation
        has it off."""
        return (
            self.user_switch_in(view, tenant_id, user_id)[0],
            self.conversation_disabled_in(view, tenant_id, user_id, conversation_id),
        )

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

        Raises :class:`MemoryWithheld` for a text memory never keeps (ADR 0192); the caller decides
        whether to skip that entry and go on within the same transaction.
        """
        if not entry.tenant_id or not entry.user_id or not entry.id:
            raise ValueError("Memory import requires a tenant, owner and entry ID")
        refuse_withheld(entry.content)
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
        """Store one new entry, its text sealed by the cipher. Raises :class:`MemoryWithheld` when
        ``content`` is a text memory never keeps (ADR 0192)."""
        refuse_withheld(content)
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
                "shareable": False,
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
        shareable: bool | None = None,
        reauthor: bool = False,
    ) -> MemoryEntry | None:
        """Overwrite fields in place. ``reauthor`` with new ``content`` flips the entry to
        ``user_edit`` / ``explicit``: text the user rewrote by hand is theirs, and the prompt
        rendering partitions on provenance, so it must stop being rendered as inferred. Text that
        changes without ``reauthor`` (an extracted update) makes the entry private again: its owner
        shared the old text, not the new one. A new type sets ``valid_until`` to the new type's
        lifetime counted from the change, and keeps ``valid_from``, the date the entry was learned
        (ADR 0193). ``content`` equal to the stored text is no change of text: the entry keeps its
        author and its sharing.

        Raises :class:`MemoryWithheld` when ``content`` is a text memory never keeps (ADR 0192)."""
        row = txn.get(ENTRIES, (tenant_id, user_id, memory_id))
        if row is None:
            return None
        now = now_utc()
        if content is not None and content != self._opened(tenant_id, user_id, row["content"]):
            refuse_withheld(content)
            row["content"] = self._sealed(tenant_id, user_id, content)
            if reauthor:
                row["provenance"] = MemoryProvenance.USER_EDIT.value
                row["layer"] = MemoryLayer.EXPLICIT.value
            else:
                row["shareable"] = False
        if memory_type is not None and memory_type.value != row["type"]:
            row["type"] = memory_type.value
            ttl = MEMORY_TTL[memory_type]
            row["valid_until"] = None if ttl is None else now + ttl
        if confidence is not None:
            row["confidence"] = float(confidence)
        if shareable is not None:
            row["shareable"] = shareable
        row["updated_at"] = now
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
        row = txn.get(GENERATIONS, (tenant_id, user_id)) or {}
        txn.put(GENERATIONS, (tenant_id, user_id), {"value": row.get("value", 0) + 1})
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

    @classmethod
    def set_user_enabled_in(cls, txn: WriteView, tenant_id: str, user_id: str, enabled: bool) -> None:
        """Turn memory on or off, keeping the consent mode the user chose, so switching back on
        returns them to it."""
        cls.set_user_switch_in(txn, tenant_id, user_id, enabled=enabled, consent=None)

    @staticmethod
    def set_user_switch_in(
        txn: WriteView, tenant_id: str, user_id: str, *, enabled: bool | None, consent: ConsentMode | None
    ) -> None:
        """Change either half of the user switch, or both in one write; ``None`` keeps that half."""
        row = txn.get(USER_SWITCH, (tenant_id, user_id)) or {}
        txn.put(
            USER_SWITCH,
            (tenant_id, user_id),
            {
                "enabled": bool(row.get("enabled", True)) if enabled is None else enabled,
                "consent": row.get("consent") if consent is None else consent.value,
                "updated_at": now_utc(),
            },
        )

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

    # --- proposals --------------------------------------------------------------------------------

    def _previous_in(self, view: ReadView, tenant_id: str, user_id: str, candidate: MemoryCandidate) -> str | None:
        """The current text of the entry an ``update`` would replace, ``None`` for anything else or
        when that entry is gone."""
        if candidate.action != "update" or candidate.target_id is None:
            return None
        row = view.get(ENTRIES, (tenant_id, user_id, candidate.target_id))
        return None if row is None else self._entry(tenant_id, user_id, candidate.target_id, row).content

    def _proposal(self, view: ReadView, tenant_id: str, user_id: str, proposal_id: str, row: dict) -> MemoryProposal:
        content = self.cipher.decrypt(row["content"], tenant_id=tenant_id, user_id=user_id).decode("utf-8")
        candidate = MemoryCandidate(
            content=content,
            type=MemoryType(row["type"]),
            action=row["action"],
            target_id=row.get("target_id"),
            confidence=float(row["confidence"]),
        )
        return MemoryProposal(
            id=proposal_id,
            tenant_id=tenant_id,
            user_id=user_id,
            conversation_id=row["conversation_id"],
            candidate=candidate,
            created_at=row["created_at"],
            expires_at=row["expires_at"],
            previous=self._previous_in(view, tenant_id, user_id, candidate),
            claim_token=row.get("claim_token"),
            generation=row.get("generation", 0),
        )

    def _proposal_row(
        self,
        tenant_id: str,
        user_id: str,
        conversation_id: str,
        candidate: MemoryCandidate,
        *,
        created_at: datetime,
        expires_at: datetime,
    ) -> dict:
        return {
            "conversation_id": conversation_id,
            "action": candidate.action,
            "type": candidate.type.value,
            "content": self._sealed(tenant_id, user_id, candidate.content),
            "target_id": candidate.target_id,
            "confidence": float(candidate.confidence),
            "created_at": created_at,
            "expires_at": expires_at,
            "claimed_at": None,
        }

    def list_proposals_in(
        self, view: ReadView, tenant_id: str, user_id: str, now: datetime, conversation_id: str | None = None
    ) -> list[MemoryProposal]:
        """One user's waiting proposals, oldest first; only those from ``conversation_id`` when named."""
        rows = [
            (key[2], row) for key, row in view.prefix(PROPOSALS, tenant_id, user_id) if proposal_is_waiting(row, now)
        ]
        if conversation_id is not None:
            rows = [(proposal_id, row) for proposal_id, row in rows if row["conversation_id"] == conversation_id]
        proposals = [self._proposal(view, tenant_id, user_id, proposal_id, row) for proposal_id, row in rows]
        proposals.sort(key=lambda proposal: (proposal.created_at, proposal.id))
        return proposals

    def add_proposals_in(
        self,
        txn: WriteView,
        tenant_id: str,
        user_id: str,
        conversation_id: str,
        candidates: Sequence[MemoryCandidate],
        *,
        expires_at: datetime,
        max_pending: int,
    ) -> list[MemoryProposal]:
        """Store ``candidates`` as proposals, sweeping the user's lapsed ones and dropping the
        oldest beyond ``max_pending``. A candidate the user already has a live proposal for — same
        action, target and text, from any conversation, waiting or being saved — refreshes that
        proposal with what was found last and moves it to this conversation, so a repeat never adds
        a second proposal and the one waiting follows the conversation that said it last: its
        erasure and its strip above the composer. A save in progress keeps its claim, and settles
        the refreshed row as it would have settled the old one. A conversation erased since its
        turn committed gets none: the erasure already ran, and nothing would sweep them again.
        Raises :class:`MemoryWithheld` when a candidate's text is one memory never keeps
        (ADR 0192), before anything is written; a reinforce carries no text of its own and passes."""
        for candidate in candidates:
            if candidate.action != "reinforce":
                refuse_withheld(candidate.content)
        if self._erased_in(txn, tenant_id, conversation_id):
            return []
        now = now_utc()
        waiting = {
            candidate_identity(
                row["action"],
                row.get("target_id"),
                self.cipher.decrypt(row["content"], tenant_id=tenant_id, user_id=user_id).decode("utf-8"),
            ): (key[2], row)
            for key, row in txn.prefix(PROPOSALS, tenant_id, user_id)
            if proposal_is_live(row, now)
        }
        stored: list[MemoryProposal] = []
        for candidate in candidates:
            identity = candidate_identity(candidate.action, candidate.target_id, candidate.content)
            if identity in waiting:
                proposal_id, found = waiting[identity]
                if found["conversation_id"] != conversation_id:
                    txn.delete(PROPOSALS_BY_CONVERSATION, (tenant_id, found["conversation_id"], proposal_id))
                    txn.put(PROPOSALS_BY_CONVERSATION, (tenant_id, conversation_id, proposal_id), {"user_id": user_id})
                row = {
                    **self._proposal_row(
                        tenant_id, user_id, conversation_id, candidate, created_at=now, expires_at=expires_at
                    ),
                    "claimed_at": found.get("claimed_at"),
                    "claim_token": found.get("claim_token"),
                    "generation": found.get("generation", 0),
                }
            else:
                proposal_id = uuid.uuid4().hex
                row = self._proposal_row(
                    tenant_id, user_id, conversation_id, candidate, created_at=now, expires_at=expires_at
                )
                txn.put(PROPOSALS_BY_CONVERSATION, (tenant_id, conversation_id, proposal_id), {"user_id": user_id})
            txn.put(PROPOSALS, (tenant_id, user_id, proposal_id), row)
            waiting[identity] = (proposal_id, row)
            stored.append(
                MemoryProposal(
                    id=proposal_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    conversation_id=row["conversation_id"],
                    candidate=candidate,
                    created_at=now,
                    expires_at=expires_at,
                    previous=self._previous_in(txn, tenant_id, user_id, candidate),
                )
            )
        self._trim_proposals_in(txn, tenant_id, user_id, now, max_pending)
        survivors = {
            proposal.id: proposal for proposal in stored if txn.get(PROPOSALS, (tenant_id, user_id, proposal.id))
        }
        return list(survivors.values())

    def claim_proposal_in(
        self, txn: WriteView, tenant_id: str, user_id: str, proposal_id: str
    ) -> MemoryProposal | None:
        """Mark one waiting proposal of this user as being saved and return it — the claim that
        makes a second save of the same proposal wait its turn. ``None`` when missing, lapsed or
        not theirs. Raises :class:`MemoryProposalBusy` while another save holds it."""
        row = txn.get(PROPOSALS, (tenant_id, user_id, proposal_id))
        now = now_utc()
        if row is None or not proposal_is_live(row, now):
            return None
        if proposal_is_claimed(row, now):
            raise MemoryProposalBusy(proposal_id)
        row = {
            **row,
            "claimed_at": now,
            "claim_token": uuid.uuid4().hex,
            "generation": (txn.get(GENERATIONS, (tenant_id, user_id)) or {}).get("value", 0),
        }
        txn.put(PROPOSALS, (tenant_id, user_id, proposal_id), row)
        return self._proposal(txn, tenant_id, user_id, proposal_id, row)

    def check_acceptance_in(self, txn: WriteView, proposal: MemoryProposal) -> None:
        """Fence a write in the transaction that will commit its effect."""
        row = txn.get(PROPOSALS, (proposal.tenant_id, proposal.user_id, proposal.id))
        generation = (txn.get(GENERATIONS, (proposal.tenant_id, proposal.user_id)) or {}).get("value", 0)
        if (
            row is None
            or not proposal.claim_token
            or row.get("claim_token") != proposal.claim_token
            or generation != proposal.generation
            or not proposal_is_live(row, now_utc())
            or not proposal_is_claimed(row, now_utc())
        ):
            raise MemoryProposalGone("This memory proposal is no longer available.")

    def finish_proposal_in(
        self, txn: WriteView, tenant_id: str, user_id: str, proposal_id: str, token: str | None = None
    ) -> None:
        """Delete a claimed proposal whose save landed, or which can never be saved."""
        row = txn.get(PROPOSALS, (tenant_id, user_id, proposal_id))
        if row is not None and row.get("claim_token") == token:
            self._drop_proposal_in(txn, tenant_id, user_id, proposal_id, row)

    @staticmethod
    def release_proposal_in(
        txn: WriteView, tenant_id: str, user_id: str, proposal_id: str, token: str | None = None
    ) -> None:
        """Put a claimed proposal back to waiting after its save was refused — only if it is
        still there: a "Delete all" or an erasure that removed it meanwhile stands."""
        row = txn.get(PROPOSALS, (tenant_id, user_id, proposal_id))
        if row is not None and row.get("claimed_at") is not None and row.get("claim_token") == token:
            txn.put(PROPOSALS, (tenant_id, user_id, proposal_id), {**row, "claimed_at": None, "claim_token": None})

    def drop_proposal_in(self, txn: WriteView, tenant_id: str, user_id: str, proposal_id: str) -> bool:
        """Dismiss one waiting proposal of this user. ``False`` when missing, lapsed or not theirs.
        Raises :class:`MemoryProposalBusy` while a save holds it: that save decides, and a "no"
        answered now could not undo an entry it is writing."""
        row = txn.get(PROPOSALS, (tenant_id, user_id, proposal_id))
        now = now_utc()
        if row is None or not proposal_is_live(row, now):
            return False
        if proposal_is_claimed(row, now):
            raise MemoryProposalBusy(proposal_id)
        self._drop_proposal_in(txn, tenant_id, user_id, proposal_id, row)
        return True

    def delete_proposals_in(self, txn: WriteView, tenant_id: str, user_id: str) -> int:
        """Every proposal of one user, lapsed or not — what clearing the corpus also clears."""
        rows = list(txn.prefix(PROPOSALS, tenant_id, user_id))
        for key, row in rows:
            self._drop_proposal_in(txn, tenant_id, user_id, key[2], row)
        return len(rows)

    def _trim_proposals_in(self, txn: WriteView, tenant_id: str, user_id: str, now: datetime, max_pending: int) -> None:
        """Sweep lapsed rows, then drop the oldest waiting rows beyond ``max_pending``. A claimed row
        is left to its save, which deletes or releases it."""
        rows = list(txn.prefix(PROPOSALS, tenant_id, user_id))
        waiting = []
        for key, row in rows:
            if not proposal_is_live(row, now):
                self._drop_proposal_in(txn, tenant_id, user_id, key[2], row)
            elif not proposal_is_claimed(row, now):
                waiting.append((row["created_at"], key[2], row))
        waiting.sort(key=lambda item: (item[0], item[1]))
        for _, proposal_id, row in waiting[: max(0, len(waiting) - max_pending)]:
            self._drop_proposal_in(txn, tenant_id, user_id, proposal_id, row)

    @staticmethod
    def _erased_in(view: ReadView, tenant_id: str, conversation_id: str) -> bool:
        row = view.get(CONVERSATIONS, (tenant_id, conversation_id))
        return row is not None and row.get("status") == "deleted"

    @staticmethod
    def _drop_proposal_in(txn: WriteView, tenant_id: str, user_id: str, proposal_id: str, row: dict) -> None:
        txn.delete(PROPOSALS, (tenant_id, user_id, proposal_id))
        txn.delete(PROPOSALS_BY_CONVERSATION, (tenant_id, row["conversation_id"], proposal_id))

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

    async def aswitches(self, tenant_id: str, user_id: str, conversation_id: str) -> tuple[bool, bool]:
        return await self.db.aread(lambda view: self.switches_in(view, tenant_id, user_id, conversation_id))

    async def auser_switch(self, tenant_id: str, user_id: str) -> tuple[bool, ConsentMode | None]:
        return await self.db.aread(lambda view: self.user_switch_in(view, tenant_id, user_id))

    async def alist_proposals(
        self, tenant_id: str, user_id: str, conversation_id: str | None = None
    ) -> list[MemoryProposal]:
        now = now_utc()
        return await self.db.aread(lambda view: self.list_proposals_in(view, tenant_id, user_id, now, conversation_id))

    async def aadd_proposals(
        self,
        tenant_id: str,
        user_id: str,
        conversation_id: str,
        candidates: Sequence[MemoryCandidate],
        *,
        expires_at: datetime,
        max_pending: int,
    ) -> list[MemoryProposal]:
        return await self.db.awrite(
            lambda txn: self.add_proposals_in(
                txn, tenant_id, user_id, conversation_id, candidates, expires_at=expires_at, max_pending=max_pending
            ),
            MEMORY_MODULE.module_id,
            replicate=self._ctx(tenant_id, conversation_id),
        )

    async def aclaim_proposal(self, tenant_id: str, user_id: str, proposal_id: str) -> MemoryProposal | None:
        return await self.db.awrite(
            lambda txn: self.claim_proposal_in(txn, tenant_id, user_id, proposal_id),
            MEMORY_MODULE.module_id,
            replicate=self._ctx(tenant_id),
        )

    async def afinish_proposal(self, tenant_id: str, user_id: str, proposal_id: str, token: str | None = None) -> None:
        await self.db.awrite(
            lambda txn: self.finish_proposal_in(txn, tenant_id, user_id, proposal_id, token),
            MEMORY_MODULE.module_id,
            replicate=self._ctx(tenant_id),
        )

    async def arelease_proposal(self, tenant_id: str, user_id: str, proposal_id: str, token: str | None = None) -> None:
        await self.db.awrite(
            lambda txn: self.release_proposal_in(txn, tenant_id, user_id, proposal_id, token),
            MEMORY_MODULE.module_id,
            replicate=self._ctx(tenant_id),
        )

    async def adrop_proposal(self, tenant_id: str, user_id: str, proposal_id: str) -> bool:
        return await self.db.awrite(
            lambda txn: self.drop_proposal_in(txn, tenant_id, user_id, proposal_id),
            MEMORY_MODULE.module_id,
            replicate=self._ctx(tenant_id),
        )

    async def adelete_proposals(self, tenant_id: str, user_id: str) -> int:
        return await self.db.awrite(
            lambda txn: self.delete_proposals_in(txn, tenant_id, user_id),
            MEMORY_MODULE.module_id,
            replicate=self._ctx(tenant_id),
        )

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

    async def aset_user_switch(
        self, tenant_id: str, user_id: str, *, enabled: bool | None, consent: ConsentMode | None
    ) -> None:
        await self.db.awrite(
            lambda txn: self.set_user_switch_in(txn, tenant_id, user_id, enabled=enabled, consent=consent),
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
    "PROPOSALS",
    "PROPOSALS_BY_CONVERSATION",
    "CLAIM_LEASE",
    "SCHEMA",
    "USER_SWITCH",
    "MemoryStore",
    "erase_conversation",
    "erase_tenant",
    "proposal_is_claimed",
    "proposal_is_live",
    "proposal_is_waiting",
]
