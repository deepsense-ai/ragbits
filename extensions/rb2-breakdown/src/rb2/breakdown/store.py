"""Where breakdowns live: one row per breakdown, and two indexes that find it from a conversation or a section.

A breakdown row holds its sections inline, so every change — a new summary, one section's content, a
conversation bound to a section — is one read-modify-write of one row under the database's single
writer, and the canvas always reads a consistent breakdown.

``conversations`` says what a conversation is to a breakdown: its *home* (the conversation it was
made in) or a *deep dive* (bound to one section). A conversation is at most one of those, for at most
one breakdown. ``sections`` finds the breakdown a ``/deep-dive <id>`` launch names.

Every read and write is scoped by tenant and checked against the breakdown's owner: a breakdown is
its author's, like the conversations it was made from.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable, Sequence
from typing import Any

from rb2.db import Context, Database, ModuleHandle, ReadView, Schema, WriteView
from rb2.ext.record import DependentConversation, now_utc

from .model import (
    MAX_BRIEF,
    MAX_CONTENT,
    MAX_SECTIONS,
    MAX_TITLE,
    STATUSES,
    Catalog,
    SectionDraft,
    StructureError,
    Template,
    section,
    validate_data,
)

#: The extension id, spelled once: entry point, ``Extension.id`` and storage namespace (ADR 0020).
EXTENSION_ID = "breakdown"

MODULE = ModuleHandle(EXTENSION_ID)
BREAKDOWNS = MODULE.table("breakdowns", key=("tenant_id", "breakdown_id"))
CONVERSATIONS = MODULE.table("conversations", key=("tenant_id", "conversation_id"))
SECTIONS = MODULE.table("sections", key=("tenant_id", "section_id"))
SCHEMA = Schema(version=1, tables=[BREAKDOWNS, CONVERSATIONS, SECTIONS])

#: What a deep dive's conversation is called in the erase question's list of dependents.
DEEP_DIVE_KIND = f"{EXTENSION_ID}.deep_dive"


class BreakdownError(ValueError):
    """A breakdown or section that is not there (or not the caller's); the message is for the model."""


class Refused(BreakdownError):
    """A change the breakdown refuses: data that does not fit, a fixed section, a template's shape."""


class StaleRevision(BreakdownError):
    """The breakdown changed since the editor read it (the canvas sent an older ``revision``)."""


def _now() -> str:
    return now_utc().isoformat()


def _new_id() -> str:
    return secrets.token_hex(4)


def owned_breakdown(view: ReadView, tenant: str, user: str, breakdown_id: str) -> dict[str, Any] | None:
    """The breakdown, when it exists and is ``user``'s; otherwise ``None`` (the two are not told apart)."""
    row = view.get(BREAKDOWNS, (tenant, breakdown_id))
    return row if row is not None and row.get("owner_user_id") == user else None


def link_of(view: ReadView, tenant: str, conversation_id: str) -> dict[str, Any] | None:
    """What ``conversation_id`` is to a breakdown: ``{"breakdown_id", "role", "section_id"?}``, or ``None``."""
    return view.get(CONVERSATIONS, (tenant, conversation_id))


def section_target(view: ReadView, tenant: str, user: str, section_id: str) -> dict[str, Any] | None:
    """The breakdown holding ``section_id``, when it is ``user``'s."""
    entry = view.get(SECTIONS, (tenant, section_id))
    return owned_breakdown(view, tenant, user, entry["breakdown_id"]) if entry else None


def bind_deep_dive_in(txn: WriteView, tenant: str, user: str, conversation_id: str, section_id: str) -> bool:
    """Make ``conversation_id`` a deep dive into ``section_id`` (a section to do becomes in progress).

    Idempotent; refuses (``False``) a section that is not the user's, and a conversation already tied
    to a breakdown — a home stays a home, and a deep dive stays with its section. Runs inside a
    caller's transaction (the turn's ``in_commit``).
    """
    if link_of(txn, tenant, conversation_id) is not None:
        return False
    row = section_target(txn, tenant, user, section_id)
    item = section(row, section_id) if row else None
    if row is None or item is None:
        return False
    if conversation_id not in item.setdefault("conversations", []):
        item["conversations"].append(conversation_id)
    if item.get("status") == "todo":
        item["status"] = "in_progress"
    item["updated_at"] = row["updated_at"] = _now()
    row["revision"] = row.get("revision", 1) + 1
    txn.put(BREAKDOWNS, (tenant, row["breakdown_id"]), row)
    txn.put(
        CONVERSATIONS,
        (tenant, conversation_id),
        {"breakdown_id": row["breakdown_id"], "role": "deep_dive", "section_id": section_id},
    )
    return True


class BreakdownStore:
    """Breakdown reads and changes for one person, each in a transaction of its own."""

    def __init__(self, db: Database, tenant: str, user: str, catalog: Catalog) -> None:
        self.db = db
        self.tenant = tenant
        self.user = user
        self.catalog = catalog

    async def _write(self, fn: Callable[[WriteView], Any]) -> Any:
        return await self.db.awrite(fn, MODULE.module_id, replicate=Context(self.tenant))

    async def breakdown(self, breakdown_id: str) -> dict[str, Any] | None:
        return await self.db.aread(lambda view: owned_breakdown(view, self.tenant, self.user, breakdown_id))

    async def for_conversation(self, conversation_id: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """``(breakdown, link)`` for a conversation; ``(None, None)`` when it is tied to none of the user's."""

        def read(view: ReadView) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
            link = link_of(view, self.tenant, conversation_id)
            row = owned_breakdown(view, self.tenant, self.user, link["breakdown_id"]) if link else None
            return (row, link) if row else (None, None)

        return await self.db.aread(read)

    async def for_section(self, section_id: str) -> dict[str, Any] | None:
        return await self.db.aread(lambda view: section_target(view, self.tenant, self.user, section_id))

    async def create(
        self,
        home_conversation_id: str,
        title: str,
        goal: str,
        drafts: Sequence[SectionDraft],
        template: Template | None = None,
    ) -> dict[str, Any]:
        """A new breakdown homed in ``home_conversation_id``; refused when that conversation already has one.

        From a template, the template's sections come first, in its order; ``drafts`` are extra sections,
        refused unless the template is extensible. Free, ``drafts`` are the sections.
        """
        now = _now()
        sections = [_template_row(spec, now) for spec in template.sections] if template else []
        if drafts and template is not None and not template.extensible:
            raise Refused(f"The template {template.id} has fixed sections; start it without extra sections.")
        if len(sections) + len(drafts) > MAX_SECTIONS:
            raise Refused(f"A breakdown holds at most {MAX_SECTIONS} sections.")
        if not sections and not drafts:
            raise Refused("Give the breakdown at least one section.")
        self._check_specialists(drafts)
        sections += [_draft_row(draft, now) for draft in drafts]

        def save(txn: WriteView) -> dict[str, Any]:
            if link_of(txn, self.tenant, home_conversation_id) is not None:
                raise Refused(
                    "This conversation already has a breakdown (or deep-dives a section of one); change it instead."
                )
            row: dict[str, Any] = {
                "breakdown_id": _new_id(),
                "owner_user_id": self.user,
                "home_conversation_id": home_conversation_id,
                "template": template.id if template else None,
                "title": title.strip()[:MAX_TITLE],
                "goal": goal.strip()[:MAX_BRIEF],
                "summary": "",
                "revision": 1,
                "created_at": now,
                "updated_at": now,
                "sections": sections,
            }
            txn.put(BREAKDOWNS, (self.tenant, row["breakdown_id"]), row)
            txn.put(
                CONVERSATIONS,
                (self.tenant, home_conversation_id),
                {"breakdown_id": row["breakdown_id"], "role": "home"},
            )
            for item in sections:
                txn.put(SECTIONS, (self.tenant, item["id"]), {"breakdown_id": row["breakdown_id"]})
            return row

        return await self._write(save)

    async def change(
        self,
        breakdown_id: str,
        edit: Callable[[dict[str, Any], WriteView], None],
        *,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        """Apply ``edit(row, txn)`` to the user's breakdown and store it as the next revision.

        With ``expected_revision`` (a person editing on the canvas) the change is refused with
        :class:`StaleRevision` when the breakdown moved on since they read it — the model may have
        rewritten what they were editing.
        """

        def save(txn: WriteView) -> dict[str, Any]:
            row = owned_breakdown(txn, self.tenant, self.user, breakdown_id)
            if row is None:
                raise BreakdownError(f"There is no breakdown {breakdown_id!r}.")
            if expected_revision is not None and row.get("revision", 1) != expected_revision:
                raise StaleRevision("The breakdown changed since it was read; read it again.")
            edit(row, txn)
            row["revision"] = row.get("revision", 1) + 1
            row["updated_at"] = _now()
            txn.put(BREAKDOWNS, (self.tenant, breakdown_id), row)
            return row

        return await self._write(save)

    async def add_section(
        self, breakdown_id: str, draft: SectionDraft, *, expected_revision: int | None = None
    ) -> dict[str, Any]:
        self._check_specialists([draft])

        def edit(row: dict[str, Any], txn: WriteView) -> None:
            if not self.catalog.extensible(row):
                raise Refused("This breakdown's sections are fixed by its template; none can be added.")
            if len(row["sections"]) >= MAX_SECTIONS:
                raise Refused(f"A breakdown holds at most {MAX_SECTIONS} sections.")
            item = _draft_row(draft, _now())
            row["sections"].append(item)
            txn.put(SECTIONS, (self.tenant, item["id"]), {"breakdown_id": breakdown_id})

        return await self.change(breakdown_id, edit, expected_revision=expected_revision)

    async def edit_section(
        self, breakdown_id: str, section_id: str, *, expected_revision: int | None = None, **fields: Any
    ) -> dict[str, Any]:
        """Set the given fields (``title``, ``brief``, ``status``, ``content``, ``data``, ``edited_by``) of one section.

        ``data`` is a structured section's content, validated against its template section's schema;
        ``content`` is a free section's markdown — each is refused on the other kind. ``edited_by``
        says who wrote the content last (``"user"`` or ``"assistant"``); it is kept only alongside a
        change to the content.
        """
        if (status := fields.get("status")) is not None and status not in STATUSES:
            raise Refused(f"Status must be one of {', '.join(STATUSES)}.")
        if fields.get("content") is None and fields.get("data") is None:
            fields.pop("edited_by", None)
        if fields.get("content") is not None:
            fields["content"] = fields["content"][:MAX_CONTENT]

        def edit(row: dict[str, Any], txn: WriteView) -> None:
            item = section(row, section_id)
            if item is None:
                raise BreakdownError(f"Breakdown {breakdown_id!r} has no section {section_id!r}.")
            spec = self.catalog.spec(row, item)
            structured = spec is not None and spec.schema is not None
            if fields.get("data") is not None:
                if not structured:
                    raise Refused(f"Section “{item['title']}” is free text: write it as `content`, not `data`.")
                try:
                    fields["data"] = validate_data(spec, fields["data"])
                except StructureError as exc:
                    raise Refused(str(exc)) from exc
            if fields.get("content") is not None and structured:
                raise Refused(f"Section “{item['title']}” is structured: write it as `data` matching its shape.")
            item.update({key: value for key, value in fields.items() if value is not None})
            item["updated_at"] = _now()

        return await self.change(breakdown_id, edit, expected_revision=expected_revision)

    async def remove_section(
        self, breakdown_id: str, section_id: str, *, expected_revision: int | None = None
    ) -> dict[str, Any]:
        """Take a free section off the breakdown; its deep dives stay, no longer tied to it.

        A template's own section is refused: every breakdown of the template has it.
        """

        def edit(row: dict[str, Any], txn: WriteView) -> None:
            item = section(row, section_id)
            if item is None:
                raise BreakdownError(f"Breakdown {breakdown_id!r} has no section {section_id!r}.")
            if self.catalog.spec(row, item) is not None:
                raise Refused(f"“{item['title']}” is one of the template's sections and cannot be removed.")
            row["sections"].remove(item)
            txn.delete(SECTIONS, (self.tenant, section_id))
            for cid in item.get("conversations", []):
                if (bound := link_of(txn, self.tenant, cid)) and bound.get("section_id") == section_id:
                    txn.delete(CONVERSATIONS, (self.tenant, cid))

        return await self.change(breakdown_id, edit, expected_revision=expected_revision)

    async def bind(self, conversation_id: str, section_id: str) -> bool:
        return await self._write(
            lambda txn: bind_deep_dive_in(txn, self.tenant, self.user, conversation_id, section_id)
        )

    def _check_specialists(self, drafts: Sequence[SectionDraft]) -> None:
        offered = self.catalog.specialists
        unknown = sorted({d.specialist for d in drafts if d.specialist and d.specialist not in offered})
        if unknown:
            names = ", ".join(sorted(offered)) or "none"
            raise Refused(f"Unknown specialist {', '.join(unknown)}. Offered specialists: {names}.")


def _template_row(spec: Any, now: str) -> dict[str, Any]:
    return {
        "id": _new_id(),
        "key": spec.id,
        "title": spec.title[:MAX_TITLE],
        "brief": spec.brief[:MAX_BRIEF],
        "specialist": spec.specialist,
        "status": "todo",
        "content": "",
        "data": None,
        "edited_by": None,
        "conversations": [],
        "updated_at": now,
    }


def _draft_row(draft: SectionDraft, now: str) -> dict[str, Any]:
    return {
        "id": _new_id(),
        "key": None,
        "title": draft.title.strip()[:MAX_TITLE],
        "brief": draft.brief.strip()[:MAX_BRIEF],
        "specialist": draft.specialist or None,
        "status": "todo",
        "content": (content := draft.content.strip()[:MAX_CONTENT]),
        "data": None,
        "edited_by": "assistant" if content else None,
        "conversations": [],
        "updated_at": now,
    }


# --- erasure (ADR 0184) -------------------------------------------------------------------------


def dependents(view: ReadView, tenant: str, conversation_id: str) -> list[DependentConversation]:
    """A home conversation's deep dives: what erasing the breakdown's source may also erase."""
    link = link_of(view, tenant, conversation_id)
    if link is None or link["role"] != "home":
        return []
    row = view.get(BREAKDOWNS, (tenant, link["breakdown_id"]))
    if row is None:
        return []
    return [
        DependentConversation(conversation_id=cid, kind=DEEP_DIVE_KIND, title=item["title"])
        for item in row.get("sections", [])
        for cid in item.get("conversations", [])
    ]


def erase_conversation(view: WriteView, tenant: str, conversation_id: str) -> dict[str, int]:
    """Erasing a home conversation erases its breakdown; erasing a deep dive unbinds it.

    The breakdown is what the home conversation made, so it goes with it (its deep dives stay,
    unbound, unless the person also chose to erase them as dependents). A deep dive's content is the
    breakdown's record and stays on the canvas.
    """
    link = link_of(view, tenant, conversation_id)
    if link is None:
        return {}
    counts = {CONVERSATIONS.name: int(view.delete(CONVERSATIONS, (tenant, conversation_id)))}
    row = view.get(BREAKDOWNS, (tenant, link["breakdown_id"]))
    if row is None:
        return counts
    if link["role"] == "home":
        for item in row.get("sections", []):
            view.delete(SECTIONS, (tenant, item["id"]))
            for cid in item.get("conversations", []):
                if (bound := link_of(view, tenant, cid)) and bound["breakdown_id"] == row["breakdown_id"]:
                    view.delete(CONVERSATIONS, (tenant, cid))
        view.delete(BREAKDOWNS, (tenant, row["breakdown_id"]))
        counts[BREAKDOWNS.name] = 1
        return counts
    item = section(row, link.get("section_id", ""))
    if item and conversation_id in item.get("conversations", []):
        item["conversations"].remove(conversation_id)
        view.put(BREAKDOWNS, (tenant, row["breakdown_id"]), row)
    return counts


def erase_tenant(view: WriteView, tenant: str) -> dict[str, int]:
    """Every breakdown, binding and index row of the tenant (a tenant deletion, ADR 0059)."""
    return {table.name: view.delete_prefix(table, tenant) for table in (BREAKDOWNS, CONVERSATIONS, SECTIONS)}


__all__ = [
    "BREAKDOWNS",
    "CONVERSATIONS",
    "DEEP_DIVE_KIND",
    "EXTENSION_ID",
    "MODULE",
    "SCHEMA",
    "SECTIONS",
    "BreakdownError",
    "BreakdownStore",
    "Refused",
    "StaleRevision",
    "bind_deep_dive_in",
    "dependents",
    "erase_conversation",
    "erase_tenant",
    "link_of",
    "owned_breakdown",
    "section_target",
]
