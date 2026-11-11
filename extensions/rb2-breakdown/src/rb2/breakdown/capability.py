"""What the breakdown hands the model each turn (ADR 0038): tools to keep a breakdown, and the breakdown itself.

What the model gets depends on what the conversation is to a breakdown:

* **Not tied to one** — ``start_breakdown`` and a short note on when one is worth making, for the
  modes the model may start by itself (:data:`~.model.Invocation` ``agent`` or ``both``). With none
  of those, nothing: such a breakdown starts only from the ``/breakdown`` command.
* **A ``/breakdown`` turn** — the person asked for one: ``start_breakdown`` for the modes the person
  may start (``user`` or ``both``), and the request as a turn block.
* **A breakdown's home** — the breakdown with every section's content, and the tools to keep it: the
  model fills the sections as the person talks with it, keeps the summary, adds and edits sections
  (as far as a template allows).
* **A deep dive** — one section: the specialist's instructions, the section's brief, shape and
  content, the rest of the breakdown for context, and ``write_section`` to write results back.

A conversation becomes a deep dive through its first message, the unlisted command
``/deep-dive <section id>``, which the canvas sends in a child conversation of the home; the turn
binds it in its commit (:mod:`.hooks`), and the turn itself is already served as the deep dive's.

Every change emits a ``breakdown.changed`` event, so the canvas in the open conversation refreshes and
the transcript shows what changed.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from rb2.ext import Capability, ContextBlock
from rb2.ext.tools import annotate_tool, bind, describe_tools, emit_event

from .model import (
    MAX_BRIEF,
    MAX_SUMMARY,
    MAX_TITLE,
    STATUS_LABEL,
    Catalog,
    SectionDraft,
    Status,
    agent_may,
    render_overview,
    render_shape,
    section,
    user_may,
)
from .store import EXTENSION_ID, BreakdownError, BreakdownStore

if TYPE_CHECKING:
    from rb2.db import Database
    from rb2.ext import TurnContext

logger = logging.getLogger("serve")

#: The CUSTOM event every change to a breakdown emits (named after the extension, ADR 0020).
BREAKDOWN_EVENT = f"{EXTENSION_ID}.changed"
#: The context blocks, by role (extension-qualified, ADR 0038).
OFFER_BLOCK = f"{EXTENSION_ID}.offer"
REQUEST_BLOCK = f"{EXTENSION_ID}.request"
HOME_BLOCK = f"{EXTENSION_ID}.home"
DEEP_DIVE_BLOCK = f"{EXTENSION_ID}.deep_dive"
#: The heading the tools are listed under (their tool annotations, ADR 0241).
TOOL_GROUP = "Breakdown"
#: How much of each section's content the home conversation sees every turn, as written.
HOME_CONTENT_CHARS = 3_000

#: The command the person starts a breakdown with: ``/breakdown [template] what to break down``.
BREAKDOWN_COMMAND = "breakdown"
#: The unlisted command the canvas starts a deep dive with: ``/deep-dive <section id>``.
DEEP_DIVE_COMMAND = "deep-dive"


#: A message that opens with one of the breakdown's commands: the name, then everything after it.
_COMMAND_RE = re.compile(r"\A\s*/(?P<name>[A-Za-z][\w:-]*)(?=\s|\Z)(?P<arguments>.*)\Z", re.DOTALL)


@dataclass(frozen=True)
class CommandCall:
    """One of the breakdown's commands as a message opens with it: ``/name arguments``."""

    name: str
    arguments: str


def parse_command(text: str | None) -> CommandCall | None:
    """The breakdown command ``text`` opens with — ``/breakdown`` or ``/deep-dive`` — or ``None``.

    Only a leading command counts, the way the composer offers it; any other ``/name`` is plain text.
    """
    match = _COMMAND_RE.match(text or "")
    if match is None or match["name"] not in (BREAKDOWN_COMMAND, DEEP_DIVE_COMMAND):
        return None
    return CommandCall(match["name"], match["arguments"].strip())


def slash_command(catalog: Catalog) -> dict[str, str] | None:
    """The ``/breakdown`` entry the web plugin offers in the composer's menu (ADR 0126), or ``None``
    when no mode is user-startable. The deep-dive launch is never listed: only the canvas sends it."""
    if not catalog.offered_by_user:
        return None
    ids = [t.id for t in catalog.templates.values() if user_may(t.invocation)]
    return {
        "name": BREAKDOWN_COMMAND,
        "description": "Break a larger piece of work into sections on a canvas beside the chat",
        "hint": f"[{'|'.join(ids)}] what to break down" if ids else "what to break down",
    }


def launched_section(ctx: TurnContext) -> str | None:
    """The section id a ``/deep-dive <id>`` turn names, or ``None``."""
    call = parse_command(ctx.user_text)
    if call is None or call.name != DEEP_DIVE_COMMAND:
        return None
    word = call.arguments.split(maxsplit=1)
    return word[0] if word else None


def launch_message(row: dict[str, Any], section_id: str) -> str:
    """The first message of a deep dive: the launch command, then the brief in the person's voice."""
    item = section(row, section_id) or {}
    title, brief = item.get("title", ""), item.get("brief", "")
    return f"/{DEEP_DIVE_COMMAND} {section_id}\n\nDeep dive: **{title}** — part of “{row['title']}”.\n\n{brief}"


def _clip(text: str | None, limit: int) -> str | None:
    if text is None:
        return None
    return text.strip()[:limit]


@dataclass
class _Scope:
    """Who the tools act for and which breakdown this conversation is tied to (mutable: start sets it).

    ``startable`` are the modes ``start_breakdown`` may start this turn: template ids, and ``None``
    for a free breakdown.
    """

    store: BreakdownStore
    conversation_id: str
    catalog: Catalog
    startable: frozenset[str | None] = field(default_factory=frozenset)
    breakdown_id: str | None = None
    section_id: str | None = None


class BreakdownTools:
    """The breakdown's tools. Every public ``async def`` is a tool; a turn binds the ones its role offers."""

    def __init__(self, scope: _Scope) -> None:
        self._scope = scope

    def _emit(self, row: dict[str, Any], change: str) -> None:
        emit_event(
            BREAKDOWN_EVENT,
            {
                "breakdown_id": row["breakdown_id"],
                "title": row["title"],
                "revision": row.get("revision", 1),
                "change": change,
                "home_conversation_id": row["home_conversation_id"],
            },
        )

    def _breakdown_id(self) -> str:
        if self._scope.breakdown_id is None:
            raise BreakdownError("This conversation has no breakdown yet; start one first.")
        return self._scope.breakdown_id

    @annotate_tool(title="Start breakdown", group=TOOL_GROUP, open_world=False)
    async def start_breakdown(
        self,
        title: str,
        goal: str,
        sections: list[SectionDraft] | None = None,
        template: str | None = None,
    ) -> str:
        """Break a larger piece of work into sections, on a canvas shown to the user beside this chat.

        Either name a template — the application's fixed set of sections for that kind of work — or
        leave it null and decide the sections yourself (one per bigger chunk of the work), if free
        breakdowns are offered. Start each free section's content with whatever the conversation
        already settled for it. You then fill the sections yourself as you talk with the user; a
        section that needs focused research can get a deep dive, a conversation of its own.

        Args:
            title: A short name, e.g. "Japan, two weeks in April".
            goal: One or two sentences: what it is for and the constraints known so far.
            sections: Free: the sections, in the order they should be tackled. With a template: extra
                sections beyond its own, only when the template allows them; usually none.
            template: The id of the template to start from, as listed; null for a free breakdown.
        """
        catalog = self._scope.catalog
        template = template or None  # an empty id is a free breakdown, as models spell it
        if template not in self._scope.startable:
            offered = ", ".join(sorted(t or "free (null)" for t in self._scope.startable)) or "none"
            return f"That breakdown cannot be started here. Startable: {offered}."
        chosen = catalog.template(template)
        try:
            row = await self._scope.store.create(
                self._scope.conversation_id, title[:MAX_TITLE], goal[:MAX_BRIEF], sections or [], chosen
            )
        except BreakdownError as exc:
            return str(exc)
        self._scope.breakdown_id = row["breakdown_id"]
        self._emit(row, "Breakdown started")
        return "The breakdown is on the canvas beside the chat.\n\n" + render_overview(row, catalog)

    @annotate_tool(title="Update breakdown", group=TOOL_GROUP, open_world=False, idempotent=True)
    async def update_breakdown(
        self, summary: str | None = None, title: str | None = None, goal: str | None = None
    ) -> str:
        """Change the breakdown's summary, title or goal. Fields left null stay as they are.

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

            row = await self._scope.store.change(self._breakdown_id(), edit)
        except BreakdownError as exc:
            return str(exc)
        self._emit(row, "Summary updated" if summary is not None else "Breakdown updated")
        return "Breakdown updated."

    @annotate_tool(title="Add section", group=TOOL_GROUP, open_world=False)
    async def add_section(self, title: str, brief: str, specialist: str | None = None) -> str:
        """Add a section to the breakdown (refused when its template fixes the sections).

        Args:
            title: A short name for this section.
            brief: What it must find out or decide, with every constraint known.
            specialist: The id of the specialist to run its deep dive, from the listed ones; null for none.
        """
        try:
            draft = SectionDraft(title=title[:MAX_TITLE], brief=brief[:MAX_BRIEF], specialist=specialist)
            row = await self._scope.store.add_section(self._breakdown_id(), draft)
        except (BreakdownError, ValueError) as exc:
            return str(exc)
        self._emit(row, f"Added “{draft.title}”")
        return f"Added section {row['sections'][-1]['id']}."

    @annotate_tool(title="Update section", group=TOOL_GROUP, open_world=False, idempotent=True)
    async def update_section(
        self,
        section_id: str,
        status: Status | None = None,
        title: str | None = None,
        brief: str | None = None,
    ) -> str:
        """Change one section's status, title or brief. Fields left null stay as they are.

        Args:
            section_id: The section's id, as the breakdown lists it.
            status: todo, in_progress, blocked or done.
            title: A new title.
            brief: A new brief.
        """
        try:
            row = await self._scope.store.edit_section(
                self._breakdown_id(),
                section_id,
                status=status,
                title=_clip(title, MAX_TITLE),
                brief=_clip(brief, MAX_BRIEF),
            )
        except BreakdownError as exc:
            return str(exc)
        name = (section(row, section_id) or {}).get("title")
        self._emit(row, f"“{name}” is {STATUS_LABEL[status].lower()}" if status else f"“{name}” edited")
        return "Section updated."

    @annotate_tool(title="Write section", group=TOOL_GROUP, open_world=False, idempotent=True)
    async def write_section(
        self,
        section_id: str | None = None,
        content: str | None = None,
        data: str | None = None,
        status: Status | None = None,
    ) -> str:
        """Write a section's content on the canvas, replacing what it held.

        Call it whenever the conversation settles something worth keeping — what the user told you,
        options compared, prices, links, a decision and why — so the canvas stays the one record of
        the work. Write the whole content each time, not just what is new, and keep what the user
        wrote there themselves. A free section takes markdown `content`; a structured section (its
        shape is listed with it) takes `data` instead: a JSON object, as a string, matching its JSON schema.

        Args:
            section_id: Which section; leave null in a section's own deep dive.
            content: A free section's whole content, in markdown.
            data: A structured section's whole content: a JSON object, as a string, matching its shape.
            status: Optionally the section's new status, e.g. done once it is decided.
        """
        target = section_id or self._scope.section_id
        if target is None:
            return "Name the section this content belongs to (section_id)."
        if (content is None) == (data is None):
            return "Give either `content` (a free section) or `data` (a structured one)."
        parsed: Any = None
        if data is not None:
            try:
                parsed = json.loads(data)
            except ValueError as exc:
                return f"`data` is not valid JSON ({exc}); send the section's whole data as one JSON object."
        try:
            row = await self._scope.store.edit_section(
                self._breakdown_id(), target, content=content, data=parsed, status=status, edited_by="assistant"
            )
        except BreakdownError as exc:
            return str(exc)
        self._emit(row, f"Updated “{(section(row, target) or {}).get('title')}”")
        return "Section updated on the canvas."

    @annotate_tool(title="Read breakdown", group=TOOL_GROUP, read_only=True, idempotent=True, open_world=False)
    async def read_breakdown(self) -> str:
        """Read the whole breakdown as it stands, with every section's full content."""
        try:
            row = await self._scope.store.breakdown(self._breakdown_id())
        except BreakdownError as exc:
            return str(exc)
        if row is None:
            return "The breakdown no longer exists."
        return render_overview(row, self._scope.catalog, content_chars=MAX_SUMMARY)


#: Which tools each role binds, by method name.
_ROLE_TOOLS: dict[str, tuple[str, ...]] = {
    "none": ("start_breakdown",),
    "home": ("update_breakdown", "add_section", "update_section", "write_section", "read_breakdown"),
    "deep_dive": ("write_section", "update_section", "read_breakdown"),
}


def _render_modes(catalog: Catalog, startable: frozenset[str | None]) -> str:
    lines: list[str] = []
    if None in startable:
        lines.append("- free (template null): you decide the sections, one per bigger chunk of the work")
    for template in catalog.templates.values():
        if template.id in startable:
            names = ", ".join(s.title for s in template.sections)
            more = "; more can be added" if template.extensible else ""
            lines.append(f"- {template.id}: {template.title} — {template.description} (sections: {names}{more})")
    return "\n".join(lines)


def _render_specialists(catalog: Catalog) -> str:
    if not catalog.specialists:
        return ""
    return "\n\nSpecialists that can run a section's deep dive (give the id):\n" + "\n".join(
        f"- {s.id}: {s.title} — {s.description}" for s in catalog.specialists.values()
    )


def _render_offer(data: tuple[Catalog, frozenset[str | None]]) -> str:
    catalog, startable = data
    return (
        "## Breakdown canvas\n\n"
        "When the user wants to plan, research or do a larger piece of work with several distinct parts "
        "(a trip, a move, a launch), offer to break it down, and start one with the tool whose name ends "
        "in `start_breakdown`: a goal and its sections, each with a brief that carries every constraint "
        "already known. It opens as a canvas beside the chat, and you then fill its sections here as you "
        "talk with the user — they can edit any of it on the canvas. Do not break down a quick question.\n\n"
        "What you can start:\n" + _render_modes(catalog, startable) + _render_specialists(catalog)
    )


def _render_request(data: tuple[Catalog, frozenset[str | None], str | None, str]) -> str:
    catalog, startable, template, what = data
    if template is not None:
        how = f"Start it from the template {template} with the tool whose name ends in `start_breakdown`."
    else:
        how = (
            "Start it now with the tool whose name ends in `start_breakdown`, choosing the mode that fits "
            "from these:\n" + _render_modes(catalog, startable)
        )
    asked = f" They asked to break down: {what}" if what else " Take what to break down from the conversation."
    return (
        "## Breakdown requested\n\n"
        f"The user asked for a breakdown with the /{BREAKDOWN_COMMAND} command.{asked}\n\n{how} Fill what the "
        "conversation already settled into its sections, then tell the user what is still open."
        + _render_specialists(catalog)
    )


def _render_home(data: tuple[dict[str, Any], Catalog, bool]) -> str:
    row, catalog, asked_again = data
    template = catalog.template(row.get("template"))
    shape = (
        "- Add, retitle or refocus sections when the work's shape changes.\n"
        if catalog.extensible(row)
        else "- Its sections are fixed by its template: retitle or refocus them, but do not try to add any.\n"
    )
    text = (
        "## Breakdown canvas\n\n"
        "This conversation is the home of the breakdown below, which the user sees as a canvas beside the "
        "chat. Work it here, with the user:\n"
        "- Fill the sections yourself as the conversation goes. Whenever the user tells you something, "
        "decides something, or you work something out, write it into the matching section with the tool "
        "ending in `write_section` (its section_id), and set its status. A structured section takes `data` "
        "in its shape, a free one markdown `content`. Ask the questions that fill the emptiest sections next.\n"
        "- A section's content replaces what was there: write it whole, and keep what the user wrote "
        "there themselves — they edit the canvas directly, so the breakdown below is always current.\n"
        "- Keep the summary current with the tool ending in `update_breakdown` (decisions made, best options).\n"
        + shape
        + "- When a section needs more than this conversation can give it (long research, many options to "
        "compare), suggest its **Deep dive** button on the canvas: a conversation of its own, nested under "
        "this one, that writes back into the same section.\n"
    )
    if template is not None and template.instructions:
        text += f"\n{template.instructions}\n"
    if asked_again:
        text += (
            f"\nThe user sent /{BREAKDOWN_COMMAND} again: this conversation already has its breakdown, so work "
            "their request into it instead of starting another.\n"
        )
    return text + "\n" + render_overview(row, catalog, content_chars=HOME_CONTENT_CHARS) + _render_specialists(catalog)


def _render_deep_dive(data: tuple[dict[str, Any], str, Catalog]) -> str:
    row, section_id, catalog = data
    item = section(row, section_id) or {}
    spec = catalog.spec(row, item)
    specialist = catalog.specialists.get(item.get("specialist") or "")
    parts = ["## Deep dive\n"]
    if specialist is not None:
        parts.append(f"You are working as: {specialist.title}.\n\n{specialist.instructions}\n")
    parts.append(
        f"This conversation is a deep dive into one section of a larger breakdown: “{item.get('title')}” "
        f"(section id {section_id}). Its first message starts with `/{DEEP_DIVE_COMMAND} {section_id}` — "
        "that is how the canvas started it; the rest of that message is the brief.\n\n"
        f"Brief: {item.get('brief', '')}\n\n"
        "Research and decide what the brief asks, together with the user, going deeper than the "
        "breakdown's home conversation could. Whenever you have concrete results — options compared, "
        "prices, links, a decision and why — write the section's whole content to the canvas with the "
        "tool ending in `write_section`, building on what it already holds, and mark it done once it is "
        "settled. Stay within this section; mention what you learn that matters to another one in its content."
    )
    by_user = " (the user edited it last — keep their words)" if item.get("edited_by") == "user" else ""
    if spec is not None and spec.schema is not None:
        parts.append(f"\nThis section is {render_shape(spec)}")
        if item.get("data") is not None:
            parts.append(f"\nThe section's data so far{by_user}: {item['data']}")
    elif item.get("content"):
        parts.append(f"\nThe section's content so far{by_user}:\n{item['content']}")
    parts.append("\nThe whole breakdown, for context:\n" + render_overview(row, catalog, content_chars=200))
    return "\n".join(parts)


class BreakdownCapability:
    """The extension's agent-space part (ADR 0038): role-dependent tools and one context block."""

    def __init__(self, catalog: Catalog, *, channels: frozenset[str] | None) -> None:
        self._catalog = catalog
        self._channels = channels
        self._descriptors = {d.method_name: d for d in describe_tools(BreakdownTools, EXTENSION_ID)}
        self._by_agent = frozenset(
            [None] * agent_may(catalog.free) + [t.id for t in catalog.templates.values() if agent_may(t.invocation)]
        )
        self._by_user = frozenset(
            [None] * user_may(catalog.free) + [t.id for t in catalog.templates.values() if user_may(t.invocation)]
        )

    def _tools(self, scope: _Scope, role: str) -> list[Any]:
        instance = BreakdownTools(scope)
        return [bind(self._descriptors[name], instance) for name in _ROLE_TOOLS[role]]

    async def for_turn(self, ctx: TurnContext, db: Database) -> Capability:
        principal = ctx.principal
        if principal is None or not principal.user_id or principal.is_service_account:
            return Capability()
        if self._channels is not None and ctx.channel_id not in self._channels:
            return Capability()
        catalog = self._catalog
        store = BreakdownStore(db, ctx.tenant_id, principal.user_id, catalog)
        scope = _Scope(store=store, conversation_id=ctx.conversation_id, catalog=catalog)
        call = parse_command(ctx.user_text)
        asked = call is not None and call.name == BREAKDOWN_COMMAND and bool(self._by_user)
        row, link = await store.for_conversation(ctx.conversation_id)

        if row is not None and link is not None:
            scope.breakdown_id = row["breakdown_id"]
            if link["role"] == "home":
                block = ContextBlock(kind=HOME_BLOCK, data=(row, catalog, asked), render=_render_home)
                return Capability(tools=self._tools(scope, "home"), context=[block])
            scope.section_id = link.get("section_id")
            block = ContextBlock(kind=DEEP_DIVE_BLOCK, data=(row, scope.section_id, catalog), render=_render_deep_dive)
            return Capability(tools=self._tools(scope, "deep_dive"), context=[block])

        if (launched := launched_section(ctx)) is not None:
            # The launch turn: bound in this turn's commit (hooks.py), served as the deep dive's already.
            row = await store.for_section(launched)
            if row is not None:
                scope.breakdown_id, scope.section_id = row["breakdown_id"], launched
                block = ContextBlock(kind=DEEP_DIVE_BLOCK, data=(row, launched, catalog), render=_render_deep_dive)
                return Capability(tools=self._tools(scope, "deep_dive"), context=[block])

        if asked:
            assert call is not None
            first, _, rest = call.arguments.strip().partition(" ")
            named = first if first in catalog.templates and first in self._by_user else None
            scope.startable = frozenset({named}) if named else self._by_user | self._by_agent
            what = rest.strip() if named else call.arguments.strip()
            block = ContextBlock(
                kind=REQUEST_BLOCK,
                data=(catalog, scope.startable, named, what),
                render=_render_request,
                placement="turn",
            )
            return Capability(tools=self._tools(scope, "none"), context=[block])

        if not self._by_agent:
            return Capability()
        scope.startable = self._by_agent
        block = ContextBlock(kind=OFFER_BLOCK, data=(catalog, self._by_agent), render=_render_offer)
        return Capability(tools=self._tools(scope, "none"), context=[block])


__all__ = [
    "BREAKDOWN_COMMAND",
    "BREAKDOWN_EVENT",
    "DEEP_DIVE_BLOCK",
    "DEEP_DIVE_COMMAND",
    "HOME_BLOCK",
    "OFFER_BLOCK",
    "REQUEST_BLOCK",
    "TOOL_GROUP",
    "BreakdownCapability",
    "BreakdownTools",
    "CommandCall",
    "launch_message",
    "launched_section",
    "parse_command",
    "slash_command",
]
