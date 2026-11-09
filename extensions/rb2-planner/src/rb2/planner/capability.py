"""What the planner hands the model each turn (ADR 0038): tools to keep the plan, and the plan itself.

What the model gets depends on what the conversation is to a plan:

* **Not tied to one** — ``create_plan`` and a short note on when a plan is worth making, with the
  specialists the application offers. Most conversations never use it.
* **A plan's home** — the plan with every section's content, and the tools to keep it: the model
  fills the sections itself as the person talks with it, keeps the summary, adds and edits sections.
* **A workstream conversation** — a *deep dive* into one section: the specialist's instructions, the
  section's brief and content, the rest of the plan for context, and ``record_findings`` to write
  results back.

A conversation becomes a workstream conversation through its first message, ``/workstream <id>``,
which the canvas sends when the person starts a workstream (:data:`LAUNCH_RE`); the turn binds it in
its commit (:mod:`.hooks`), and the turn itself is already served as the workstream's.

Every change emits a ``planner.plan`` event, so the canvas in the open conversation refreshes and the
transcript shows what changed.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from rb2.adapters.pi.connected_tools import EXTENSION_PATH
from rb2.core.tools import annotate_tool, bind, describe_tools
from rb2.core.turn_events import emit_event

from .model import (
    MAX_BRIEF,
    MAX_FINDINGS,
    MAX_SUMMARY,
    MAX_TITLE,
    STATUS_LABEL,
    Specialist,
    Status,
    WorkstreamDraft,
    render_overview,
    workstream,
)
from .store import EXTENSION_ID, PlanError, PlanStore

if TYPE_CHECKING:
    from rb2.core.adapter import TurnContext
    from rb2.db import Database

logger = logging.getLogger("serve")

#: The CUSTOM event every change to a plan emits (named after the extension, ADR 0020).
PLAN_EVENT = f"{EXTENSION_ID}.plan"
#: The context blocks, by role (extension-qualified, ADR 0038).
OFFER_BLOCK = f"{EXTENSION_ID}.offer"
HOME_BLOCK = f"{EXTENSION_ID}.home"
WORKSTREAM_BLOCK = f"{EXTENSION_ID}.workstream"
#: The heading the tools are listed under (their tool annotations, ADR 0241).
TOOL_GROUP = "Planner"
#: How much of each section's content the home conversation sees every turn, as written.
HOME_FINDINGS_CHARS = 3_000

#: The first line of a message that starts a workstream conversation: ``/workstream <id>``.
LAUNCH_RE = re.compile(r"\A\s*/workstream\s+(?P<id>[0-9a-f]{8})\b")


def launched_workstream(text: str | None) -> str | None:
    """The workstream id a ``/workstream <id>`` message names, or ``None``."""
    match = LAUNCH_RE.match(text or "")
    return match.group("id") if match else None


def launch_message(row: dict[str, Any], workstream_id: str) -> str:
    """The first message of a workstream conversation: the launch line, then the brief in the person's voice."""
    item = workstream(row, workstream_id) or {}
    title, brief = item.get("title", ""), item.get("brief", "")
    return f"/workstream {workstream_id}\n\nDeep dive: **{title}** — part of “{row['title']}”.\n\n{brief}"


def _clip(text: str | None, limit: int) -> str | None:
    if text is None:
        return None
    text = text.strip()
    return text[:limit]


@dataclass
class _Scope:
    """Who the tools act for and which plan this conversation is tied to (mutable: create_plan sets it)."""

    store: PlanStore
    conversation_id: str
    specialists: Mapping[str, Specialist]
    plan_id: str | None = None
    workstream_id: str | None = None


class PlannerTools:
    """The planner's tools. Every public ``async def`` is a tool; a turn binds the ones its role offers."""

    def __init__(self, scope: _Scope) -> None:
        self._scope = scope

    def _emit(self, row: dict[str, Any], change: str) -> None:
        emit_event(
            PLAN_EVENT,
            {
                "plan_id": row["plan_id"],
                "title": row["title"],
                "revision": row.get("revision", 1),
                "change": change,
                "home_conversation_id": row["home_conversation_id"],
            },
        )

    def _plan_id(self) -> str:
        if self._scope.plan_id is None:
            raise PlanError("This conversation has no plan yet; create one first.")
        return self._scope.plan_id

    @annotate_tool(title="Create plan", group=TOOL_GROUP, open_world=False)
    async def create_plan(self, title: str, goal: str, workstreams: list[WorkstreamDraft]) -> str:
        """Create the plan canvas for a larger piece of work, shown to the user beside this chat.

        Use it when the user wants to plan or research something with several distinct parts (a trip:
        flights, hotels, transport, visas, attractions). Make one section (workstream) per bigger
        chunk of work, and start each one's content with whatever the conversation already settled
        for it. You then fill the sections yourself as you talk with the user; a section that needs
        focused research can get a deep dive, a conversation of its own started from the canvas.

        Args:
            title: A short name for the plan, e.g. "Japan, two weeks in April".
            goal: One or two sentences: what the plan is for and the constraints known so far.
            workstreams: The sections, in the order they should be tackled.
        """
        try:
            row = await self._scope.store.create(
                self._scope.conversation_id,
                title[:MAX_TITLE],
                goal[:MAX_BRIEF],
                workstreams,
                frozenset(self._scope.specialists),
            )
        except PlanError as exc:
            return str(exc)
        self._scope.plan_id = row["plan_id"]
        self._emit(row, "Plan created")
        return "The plan is on the canvas beside the chat.\n\n" + render_overview(row)

    @annotate_tool(title="Update plan", group=TOOL_GROUP, open_world=False, idempotent=True)
    async def update_plan(self, summary: str | None = None, title: str | None = None, goal: str | None = None) -> str:
        """Change the plan's summary, title or goal. Fields left null stay as they are.

        Args:
            summary: The whole summary, in markdown, replacing the previous one: the decisions made and
                the best options found across every section — what the user reads first on the canvas.
                Keep what the user wrote there themselves.
            title: A new title.
            goal: A new goal.
        """
        try:
            fields = {
                "summary": _clip(summary, MAX_SUMMARY),
                "title": _clip(title, MAX_TITLE),
                "goal": _clip(goal, MAX_BRIEF),
            }

            def edit(row: dict[str, Any], _txn: Any) -> None:
                row.update({key: value for key, value in fields.items() if value is not None})
                if fields["summary"] is not None:
                    row["summary_edited_by"] = "assistant"

            row = await self._scope.store.change(self._plan_id(), edit)
        except PlanError as exc:
            return str(exc)
        self._emit(row, "Summary updated" if summary is not None else "Plan updated")
        return "Plan updated."

    @annotate_tool(title="Add workstream", group=TOOL_GROUP, open_world=False)
    async def add_workstream(self, title: str, brief: str, specialist: str | None = None) -> str:
        """Add a section (workstream) to the plan.

        Args:
            title: A short name for this section.
            brief: What it must find out or decide, with every constraint known.
            specialist: The id of the specialist to run its deep dive, from the listed ones; null for none.
        """
        try:
            draft = WorkstreamDraft(title=title[:MAX_TITLE], brief=brief[:MAX_BRIEF], specialist=specialist)
            row = await self._scope.store.add_workstream(self._plan_id(), draft, frozenset(self._scope.specialists))
        except (PlanError, ValueError) as exc:
            return str(exc)
        self._emit(row, f"Added “{draft.title}”")
        return f"Added workstream {row['workstreams'][-1]['id']}."

    @annotate_tool(title="Update workstream", group=TOOL_GROUP, open_world=False, idempotent=True)
    async def update_workstream(
        self,
        workstream_id: str,
        status: Status | None = None,
        title: str | None = None,
        brief: str | None = None,
    ) -> str:
        """Change one section's status, title or brief. Fields left null stay as they are.

        Args:
            workstream_id: The section's workstream id, as the plan lists it.
            status: todo, in_progress, blocked or done.
            title: A new title.
            brief: A new brief.
        """
        try:
            row = await self._scope.store.edit_workstream(
                self._plan_id(),
                workstream_id,
                status=status,
                title=_clip(title, MAX_TITLE),
                brief=_clip(brief, MAX_BRIEF),
            )
        except PlanError as exc:
            return str(exc)
        item = workstream(row, workstream_id) or {}
        title = item.get("title")
        change = f"“{title}” is {STATUS_LABEL[status].lower()}" if status else f"“{title}” edited"
        self._emit(row, change)
        return "Workstream updated."

    @annotate_tool(title="Record findings", group=TOOL_GROUP, open_world=False, idempotent=True)
    async def record_findings(
        self, findings: str, workstream_id: str | None = None, status: Status | None = None
    ) -> str:
        """Write a section's content on the plan canvas, replacing what it held.

        Call it whenever the conversation settles something worth keeping — what the user told you,
        options compared, prices, links, a decision and why — so the canvas stays the one record of
        the plan. Write the whole content each time (in markdown), not just what is new, and keep
        what the user wrote there themselves.

        Args:
            findings: The section's whole content, in markdown.
            workstream_id: Which section; leave null in a section's own deep dive.
            status: Optionally the section's new status, e.g. done once it is decided.
        """
        target = workstream_id or self._scope.workstream_id
        if target is None:
            return "Name the section this content belongs to (workstream_id)."
        try:
            row = await self._scope.store.edit_workstream(
                self._plan_id(), target, findings=findings[:MAX_FINDINGS], status=status, edited_by="assistant"
            )
        except PlanError as exc:
            return str(exc)
        item = workstream(row, target) or {}
        self._emit(row, f"Updated “{item.get('title')}”")
        return "Section updated on the canvas."

    @annotate_tool(title="Read plan", group=TOOL_GROUP, read_only=True, idempotent=True, open_world=False)
    async def read_plan(self) -> str:
        """Read the whole plan as it stands, with every section's full content."""
        try:
            row = await self._scope.store.plan(self._plan_id())
        except PlanError as exc:
            return str(exc)
        if row is None:
            return "The plan no longer exists."
        return render_overview(row, findings_chars=MAX_FINDINGS)


#: Which tools each role binds, by method name.
_ROLE_TOOLS: dict[str, tuple[str, ...]] = {
    "none": ("create_plan",),
    "home": ("update_plan", "add_workstream", "update_workstream", "record_findings", "read_plan"),
    "workstream": ("record_findings", "update_workstream", "read_plan"),
}


def _render_offer(specialists: tuple[Specialist, ...]) -> str:
    text = (
        "## Plan canvas\n\n"
        "When the user wants to plan or research a larger piece of work with several distinct parts "
        "(a trip, a move, a launch), offer a plan, and make it with the tool whose name ends in "
        "`create_plan`: a goal and one section per bigger chunk of work, each with a brief that "
        "carries every constraint already known. The plan opens as a canvas beside the chat, and you "
        "then fill its sections here as you talk with the user — they can edit any of it on the canvas. "
        "Do not make a plan for a quick question."
    )
    if specialists:
        text += "\n\nSpecialists that can run a section's deep dive (give the id):\n" + "\n".join(
            f"- {s.id}: {s.title} — {s.description}" for s in specialists
        )
    return text


def _render_home(row: dict[str, Any]) -> str:
    return (
        "## Plan canvas\n\n"
        "This conversation is the home of the plan below, which the user sees as a canvas beside the "
        "chat. Work the plan here, with the user:\n"
        "- Fill the sections yourself as the conversation goes. Whenever the user tells you something, "
        "decides something, or you work something out, write it into the matching section with the tool "
        "ending in `record_findings` (its workstream_id), and set its status. Ask the questions that fill "
        "the emptiest sections next.\n"
        "- A section's content replaces what was there: write it whole, and keep what the user wrote "
        "there themselves — they edit the canvas directly, so the plan below is always current.\n"
        "- Keep the summary current with the tool ending in `update_plan` (decisions made, best options).\n"
        "- Add, retitle or refocus sections when the plan's shape changes.\n"
        "- When a section needs more than this conversation can give it (long research, many options to "
        "compare), suggest its **Deep dive** button on the canvas: a conversation of its own, by a "
        "specialist, that writes back into the same section.\n\n"
        + render_overview(row, findings_chars=HOME_FINDINGS_CHARS)
    )


def _render_workstream(data: tuple[dict[str, Any], str, Specialist | None]) -> str:
    row, workstream_id, specialist = data
    item = workstream(row, workstream_id) or {}
    parts = ["## Deep dive\n"]
    if specialist is not None:
        parts.append(f"You are working as: {specialist.title}.\n\n{specialist.instructions}\n")
    parts.append(
        f"This conversation is a deep dive into one section of a larger plan: “{item.get('title')}” "
        f"(workstream id {workstream_id}). Its first message starts with `/workstream {workstream_id}` — "
        "that is how the plan canvas started it; the rest of that message is the brief.\n\n"
        f"Brief: {item.get('brief', '')}\n\n"
        "Research and decide what the brief asks, together with the user, going deeper than the plan's "
        "main conversation could. Whenever you have concrete results — options compared, prices, links, "
        "a decision and why — write the section's whole content to the canvas with the tool ending in "
        "`record_findings`, building on what it already holds, and mark it done once it is settled. "
        "Stay within this section; mention what you learn that matters to another one in its content."
    )
    if item.get("findings"):
        by_user = " (the user edited it last — keep their words)" if item.get("edited_by") == "user" else ""
        parts.append(f"\nThe section's content so far{by_user}:\n{item['findings']}")
    parts.append("\nThe whole plan, for context:\n" + render_overview(row, findings_chars=200))
    return "\n".join(parts)


class PlannerCapability:
    """The extension's agent-space part (ADR 0038): role-dependent tools and one context block."""

    def __init__(self, specialists: tuple[Specialist, ...], *, channels: frozenset[str] | None) -> None:
        self._specialists = specialists
        self._by_id = {s.id: s for s in specialists}
        self._channels = channels
        self._descriptors = {d.method_name: d for d in describe_tools(PlannerTools, EXTENSION_ID)}

    async def for_turn(self, ctx: TurnContext, db: Database) -> Capability:
        principal = ctx.principal
        if principal is None or not principal.user_id or principal.is_service_account:
            return Capability()
        if self._channels is not None and ctx.channel_id not in self._channels:
            return Capability()
        store = PlanStore(db, ctx.tenant_id, principal.user_id)
        scope = _Scope(store=store, conversation_id=ctx.conversation_id, specialists=self._by_id)
        plan, link = await store.for_conversation(ctx.conversation_id)
        role = "none"
        if plan is not None and link is not None:
            role = link["role"]
            scope.plan_id = plan["plan_id"]
            scope.workstream_id = link.get("workstream_id")
        elif (launched := launched_workstream(ctx.user_text)) is not None:
            # The launch turn: bound in this turn's commit (hooks.py), served as the workstream's already.
            plan = await store.for_workstream(launched)
            if plan is not None:
                role, scope.plan_id, scope.workstream_id = "workstream", plan["plan_id"], launched
        tools_instance = PlannerTools(scope)
        tools = [bind(self._descriptors[name], tools_instance) for name in _ROLE_TOOLS[role]]
        if role == "none":
            block = ContextBlock(kind=OFFER_BLOCK, data=self._specialists, render=_render_offer)
        elif role == "home":
            block = ContextBlock(kind=HOME_BLOCK, data=plan, render=_render_home)
        else:
            assert plan is not None and scope.workstream_id is not None
            item = workstream(plan, scope.workstream_id) or {}
            specialist = self._by_id.get(item.get("specialist") or "")
            block = ContextBlock(
                kind=WORKSTREAM_BLOCK, data=(plan, scope.workstream_id, specialist), render=_render_workstream
            )
        return Capability(tools=tools, context=[block])


__all__ = [
    "HOME_BLOCK",
    "LAUNCH_RE",
    "OFFER_BLOCK",
    "PLAN_EVENT",
    "TOOL_GROUP",
    "WORKSTREAM_BLOCK",
    "PlannerCapability",
    "PlannerTools",
    "launch_message",
    "launched_workstream",
]
