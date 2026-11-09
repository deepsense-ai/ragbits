"""Where plans live: one row per plan, and two indexes that find a plan from a conversation or a workstream.

A plan row holds its workstreams inline, so every change to a plan — a new summary, one
workstream's findings, a conversation bound to a workstream — is one read-modify-write of one row
under the database's single writer, and the canvas always reads a consistent plan.

``conversations`` says what a conversation is to a plan: its *home* (the conversation the plan was
made in) or a *workstream* conversation (bound to one workstream). A conversation is at most one of
those, for at most one plan. ``workstreams`` finds the plan a ``/workstream <id>`` launch names.

Every read and write is scoped by tenant and checked against the plan's owner: a plan is its
author's, like the conversations it was made from.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable, Sequence
from typing import Any

from rb2.history.retention import DependentConversation
from rb2.history.tables import now_utc
from rb2.db import Context, Database, ModuleHandle, ReadView, Schema, WriteView

from .model import MAX_BRIEF, MAX_FINDINGS, MAX_TITLE, MAX_WORKSTREAMS, STATUSES, WorkstreamDraft, workstream

#: The extension id, spelled once: entry point, ``Extension.id`` and storage namespace (ADR 0020).
EXTENSION_ID = "planner"

MODULE = ModuleHandle(EXTENSION_ID)
PLANS = MODULE.table("plans", key=("tenant_id", "plan_id"))
CONVERSATIONS = MODULE.table("conversations", key=("tenant_id", "conversation_id"))
WORKSTREAMS = MODULE.table("workstreams", key=("tenant_id", "workstream_id"))
SCHEMA = Schema(version=1, tables=[PLANS, CONVERSATIONS, WORKSTREAMS])


class PlanError(ValueError):
    """A change the plan refuses; the message is written for the model that asked for it."""


class StaleRevision(PlanError):
    """The plan changed since the editor read it (the canvas sent an older ``revision``)."""


def _now() -> str:
    return now_utc().isoformat()


def _new_id() -> str:
    return secrets.token_hex(4)


def owned_plan(view: ReadView, tenant: str, user: str, plan_id: str) -> dict[str, Any] | None:
    """The plan, when it exists and is ``user``'s; otherwise ``None`` (the two are not told apart)."""
    row = view.get(PLANS, (tenant, plan_id))
    return row if row is not None and row.get("owner_user_id") == user else None


def link_of(view: ReadView, tenant: str, conversation_id: str) -> dict[str, Any] | None:
    """What ``conversation_id`` is to a plan: ``{"plan_id", "role", "workstream_id"?}``, or ``None``."""
    return view.get(CONVERSATIONS, (tenant, conversation_id))


def plan_of_conversation(view: ReadView, tenant: str, user: str, conversation_id: str) -> dict[str, Any] | None:
    """The plan a conversation is home to or works for, when it is ``user``'s."""
    link = link_of(view, tenant, conversation_id)
    return owned_plan(view, tenant, user, link["plan_id"]) if link else None


def workstream_target(view: ReadView, tenant: str, user: str, workstream_id: str) -> dict[str, Any] | None:
    """The plan holding ``workstream_id``, when it is ``user``'s."""
    entry = view.get(WORKSTREAMS, (tenant, workstream_id))
    return owned_plan(view, tenant, user, entry["plan_id"]) if entry else None


def bind_workstream_in(txn: WriteView, tenant: str, user: str, conversation_id: str, workstream_id: str) -> bool:
    """Make ``conversation_id`` the conversation working ``workstream_id`` (a todo becomes in progress).

    Idempotent; refuses (``False``) a workstream that is not the user's, and a conversation already
    tied to a plan — a home conversation stays a home, and a workstream conversation stays with its
    workstream. Runs inside a caller's transaction (the turn's ``in_commit``).
    """
    if link_of(txn, tenant, conversation_id) is not None:
        return False
    row = workstream_target(txn, tenant, user, workstream_id)
    item = workstream(row, workstream_id) if row else None
    if row is None or item is None:
        return False
    if conversation_id not in item.setdefault("conversations", []):
        item["conversations"].append(conversation_id)
    if item.get("status") == "todo":
        item["status"] = "in_progress"
    item["updated_at"] = row["updated_at"] = _now()
    row["revision"] = row.get("revision", 1) + 1
    txn.put(PLANS, (tenant, row["plan_id"]), row)
    txn.put(
        CONVERSATIONS,
        (tenant, conversation_id),
        {"plan_id": row["plan_id"], "role": "workstream", "workstream_id": workstream_id},
    )
    return True


class PlanStore:
    """Plan reads and changes for one person, each in a transaction of its own."""

    def __init__(self, db: Database, tenant: str, user: str) -> None:
        self.db = db
        self.tenant = tenant
        self.user = user

    async def _write(self, fn: Callable[[WriteView], Any]) -> Any:
        return await self.db.awrite(fn, MODULE.module_id, replicate=Context(self.tenant))

    async def plan(self, plan_id: str) -> dict[str, Any] | None:
        return await self.db.aread(lambda view: owned_plan(view, self.tenant, self.user, plan_id))

    async def for_conversation(self, conversation_id: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """``(plan, link)`` for a conversation; ``(None, None)`` when it is tied to none of the user's plans."""

        def read(view: ReadView) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
            link = link_of(view, self.tenant, conversation_id)
            plan = owned_plan(view, self.tenant, self.user, link["plan_id"]) if link else None
            return (plan, link) if plan else (None, None)

        return await self.db.aread(read)

    async def for_workstream(self, workstream_id: str) -> dict[str, Any] | None:
        return await self.db.aread(lambda view: workstream_target(view, self.tenant, self.user, workstream_id))

    async def create(
        self,
        home_conversation_id: str,
        title: str,
        goal: str,
        drafts: Sequence[WorkstreamDraft],
        specialists: frozenset[str],
    ) -> dict[str, Any]:
        """A new plan homed in ``home_conversation_id``; refused when that conversation already has one."""
        if len(drafts) > MAX_WORKSTREAMS:
            raise PlanError(f"A plan holds at most {MAX_WORKSTREAMS} workstreams.")
        _check_specialists(drafts, specialists)

        def save(txn: WriteView) -> dict[str, Any]:
            if link_of(txn, self.tenant, home_conversation_id) is not None:
                raise PlanError(
                    "This conversation already has a plan (or works one of its workstreams); change that plan instead."
                )
            now = _now()
            row: dict[str, Any] = {
                "plan_id": _new_id(),
                "owner_user_id": self.user,
                "home_conversation_id": home_conversation_id,
                "title": title.strip(),
                "goal": goal.strip(),
                "summary": "",
                "revision": 1,
                "created_at": now,
                "updated_at": now,
                "workstreams": [_workstream_row(draft, now) for draft in drafts],
            }
            txn.put(PLANS, (self.tenant, row["plan_id"]), row)
            txn.put(CONVERSATIONS, (self.tenant, home_conversation_id), {"plan_id": row["plan_id"], "role": "home"})
            for item in row["workstreams"]:
                txn.put(WORKSTREAMS, (self.tenant, item["id"]), {"plan_id": row["plan_id"]})
            return row

        return await self._write(save)

    async def change(
        self,
        plan_id: str,
        edit: Callable[[dict[str, Any], WriteView], None],
        *,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        """Apply ``edit(row, txn)`` to the user's plan and store it as the next revision.

        With ``expected_revision`` (a person editing on the canvas) the change is refused with
        :class:`StaleRevision` when the plan moved on since they read it — the model may have
        rewritten what they were editing.
        """

        def save(txn: WriteView) -> dict[str, Any]:
            row = owned_plan(txn, self.tenant, self.user, plan_id)
            if row is None:
                raise PlanError(f"There is no plan {plan_id!r}.")
            if expected_revision is not None and row.get("revision", 1) != expected_revision:
                raise StaleRevision("The plan changed since it was read; read it again.")
            edit(row, txn)
            row["revision"] = row.get("revision", 1) + 1
            row["updated_at"] = _now()
            txn.put(PLANS, (self.tenant, plan_id), row)
            return row

        return await self._write(save)

    async def add_workstream(
        self,
        plan_id: str,
        draft: WorkstreamDraft,
        specialists: frozenset[str],
        *,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        _check_specialists([draft], specialists)

        def edit(row: dict[str, Any], txn: WriteView) -> None:
            if len(row["workstreams"]) >= MAX_WORKSTREAMS:
                raise PlanError(f"A plan holds at most {MAX_WORKSTREAMS} sections.")
            item = _workstream_row(draft, _now())
            row["workstreams"].append(item)
            txn.put(WORKSTREAMS, (self.tenant, item["id"]), {"plan_id": plan_id})

        return await self.change(plan_id, edit, expected_revision=expected_revision)

    async def edit_workstream(
        self, plan_id: str, workstream_id: str, *, expected_revision: int | None = None, **fields: Any
    ) -> dict[str, Any]:
        """Set the given fields (``title``, ``brief``, ``status``, ``findings``, ``edited_by``) of one workstream.

        ``edited_by`` says who wrote the findings last (``"user"`` or ``"assistant"``); it is kept
        only alongside a change to the findings.
        """
        if (status := fields.get("status")) is not None and status not in STATUSES:
            raise PlanError(f"Status must be one of {', '.join(STATUSES)}.")
        if fields.get("findings") is None:
            fields.pop("edited_by", None)

        def edit(row: dict[str, Any], txn: WriteView) -> None:
            item = workstream(row, workstream_id)
            if item is None:
                raise PlanError(f"Plan {plan_id!r} has no section {workstream_id!r}.")
            item.update({key: value for key, value in fields.items() if value is not None})
            item["updated_at"] = _now()

        return await self.change(plan_id, edit, expected_revision=expected_revision)

    async def remove_workstream(
        self, plan_id: str, workstream_id: str, *, expected_revision: int | None = None
    ) -> dict[str, Any]:
        """Take a workstream off the plan; its deep-dive conversations stay, no longer tied to the plan."""

        def edit(row: dict[str, Any], txn: WriteView) -> None:
            item = workstream(row, workstream_id)
            if item is None:
                raise PlanError(f"Plan {plan_id!r} has no section {workstream_id!r}.")
            row["workstreams"].remove(item)
            txn.delete(WORKSTREAMS, (self.tenant, workstream_id))
            for cid in item.get("conversations", []):
                if (bound := link_of(txn, self.tenant, cid)) and bound.get("workstream_id") == workstream_id:
                    txn.delete(CONVERSATIONS, (self.tenant, cid))

        return await self.change(plan_id, edit, expected_revision=expected_revision)

    async def bind(self, conversation_id: str, workstream_id: str) -> bool:
        return await self._write(
            lambda txn: bind_workstream_in(txn, self.tenant, self.user, conversation_id, workstream_id)
        )


def _workstream_row(draft: WorkstreamDraft, now: str) -> dict[str, Any]:
    return {
        "id": _new_id(),
        "title": draft.title.strip()[:MAX_TITLE],
        "brief": draft.brief.strip()[:MAX_BRIEF],
        "specialist": draft.specialist or None,
        "status": "todo",
        "findings": (content := draft.content.strip()[:MAX_FINDINGS]),
        "edited_by": "assistant" if content else None,
        "conversations": [],
        "updated_at": now,
    }


def _check_specialists(drafts: Sequence[WorkstreamDraft], specialists: frozenset[str]) -> None:
    unknown = sorted({d.specialist for d in drafts if d.specialist and d.specialist not in specialists})
    if unknown:
        offered = ", ".join(sorted(specialists)) or "none"
        raise PlanError(f"Unknown specialist {', '.join(unknown)}. Offered specialists: {offered}.")


# --- erasure (ADR 0184) -------------------------------------------------------------------------


def dependents(view: ReadView, tenant: str, conversation_id: str) -> list[DependentConversation]:
    """A home conversation's workstream conversations: what erasing the plan's source may also erase."""
    link = link_of(view, tenant, conversation_id)
    if link is None or link["role"] != "home":
        return []
    row = view.get(PLANS, (tenant, link["plan_id"]))
    if row is None:
        return []
    return [
        DependentConversation(conversation_id=cid, kind="planner.workstream", title=item["title"])
        for item in row.get("workstreams", [])
        for cid in item.get("conversations", [])
    ]


def erase_conversation(view: WriteView, tenant: str, conversation_id: str) -> dict[str, int]:
    """Erasing a home conversation erases its plan; erasing a workstream conversation unbinds it.

    The plan is what the home conversation made, so it goes with it (its workstream conversations
    stay, unbound, unless the person also chose to erase them as dependents). A workstream
    conversation's findings are the plan's record and stay on the canvas.
    """
    link = link_of(view, tenant, conversation_id)
    if link is None:
        return {}
    counts = {CONVERSATIONS.name: int(view.delete(CONVERSATIONS, (tenant, conversation_id)))}
    row = view.get(PLANS, (tenant, link["plan_id"]))
    if row is None:
        return counts
    if link["role"] == "home":
        for item in row.get("workstreams", []):
            view.delete(WORKSTREAMS, (tenant, item["id"]))
            for cid in item.get("conversations", []):
                if (bound := link_of(view, tenant, cid)) and bound["plan_id"] == row["plan_id"]:
                    view.delete(CONVERSATIONS, (tenant, cid))
        view.delete(PLANS, (tenant, row["plan_id"]))
        counts[PLANS.name] = 1
        return counts
    item = workstream(row, link.get("workstream_id", ""))
    if item and conversation_id in item.get("conversations", []):
        item["conversations"].remove(conversation_id)
        view.put(PLANS, (tenant, row["plan_id"]), row)
    return counts


def erase_tenant(view: WriteView, tenant: str) -> dict[str, int]:
    """Every plan, binding and index row of the tenant (a tenant deletion, ADR 0059)."""
    return {table.name: view.delete_prefix(table, tenant) for table in (PLANS, CONVERSATIONS, WORKSTREAMS)}


__all__ = [
    "CONVERSATIONS",
    "EXTENSION_ID",
    "MODULE",
    "PLANS",
    "SCHEMA",
    "WORKSTREAMS",
    "PlanError",
    "PlanStore",
    "StaleRevision",
    "bind_workstream_in",
    "dependents",
    "erase_conversation",
    "erase_tenant",
    "link_of",
    "owned_plan",
    "plan_of_conversation",
    "workstream_target",
]
