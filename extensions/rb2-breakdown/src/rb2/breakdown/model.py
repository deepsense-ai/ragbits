"""The breakdown's words as values: a breakdown, its sections, and what an application declares.

A **breakdown** is a larger piece of work broken into smaller ones, shown as a canvas beside the
chat: a title, a goal, a running summary, and one **section** per smaller piece (flights, hotels,
visas for a trip). It belongs to the person who made it and is anchored to the conversation it was
made in — its *home conversation*.

Who decides the sections:

* **Free** — the model does, from the conversation (``breakdown(free=...)``).
* **A template** — the application does: a :class:`Template` names the sections up front, so every
  breakdown of that kind has the same parts (``breakdown(templates=[...])``). A template may let the
  model and the person add sections beyond its own (``extensible``).

Who may start one is each mode's :data:`Invocation`, as for a skill: ``"agent"`` — the model, when
the conversation calls for it; ``"user"`` — only the person, with the ``/breakdown`` command;
``"both"``.

A template's section may be **structured**: its ``schema`` (a pydantic model) is the shape of its
content, which the model and the person then write as data, validated on every write, instead of
markdown. A structured section may name a ``widget``: the AG-UI custom renderer
(``renderers.custom[widget]``) the canvas draws its data with. Without one the canvas shows the data
as fields.

The home conversation fills the sections. A section it cannot do justice to gets a **deep dive**: a
conversation of its own, started from the canvas as a *child* of the home conversation (nested under
it in the sidebar), which writes back into the same section. The person edits every section, and the
breakdown's title, goal and summary, on the canvas directly; ``edited_by`` remembers who wrote a
section's content last, so the model builds on the person's own words instead of overwriting them.

A **specialist** is how an application makes a deep dive an expert on its kind of work.

Rows are plain dicts (the store's shape); these helpers are the one place that reads them.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

#: A section's progress, in the order the canvas groups them.
Status = Literal["todo", "in_progress", "blocked", "done"]
STATUSES: tuple[str, ...] = ("todo", "in_progress", "blocked", "done")
STATUS_LABEL = {"todo": "To do", "in_progress": "In progress", "blocked": "Blocked", "done": "Done"}

#: Who may start a breakdown of one mode: the model, the person (``/breakdown``), or both.
Invocation = Literal["agent", "user", "both"]
INVOCATIONS: tuple[str, ...] = ("agent", "user", "both")

#: How long the model's own text may be in each field: a tool result and a context block carry it.
MAX_TITLE = 120
MAX_BRIEF = 4_000
MAX_SUMMARY = 20_000
MAX_CONTENT = 20_000
#: How many sections one breakdown holds — a canvas, not a backlog.
MAX_SECTIONS = 24

_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}\Z")


def check_id(kind: str, value: str) -> None:
    if not _ID.fullmatch(value):
        raise ValueError(f"breakdown: {kind} id {value!r} is not [a-z0-9][a-z0-9_-]* (at most 40 characters)")


def agent_may(invocation: Invocation | None) -> bool:
    return invocation in ("agent", "both")


def user_may(invocation: Invocation | None) -> bool:
    return invocation in ("user", "both")


@dataclass(frozen=True)
class Specialist:
    """An expert a deep dive can be run by.

    ``id`` is what a breakdown stores and the model names (``[a-z0-9_-]``); ``description`` says when
    it applies, for the model choosing one; ``instructions`` ride the system prompt of every turn of
    a deep dive run by it.
    """

    id: str
    title: str
    description: str
    instructions: str

    def wire(self) -> dict[str, str]:
        """What the canvas shows: never the instructions, which are the application's prompt."""
        return {"id": self.id, "title": self.title, "description": self.description}


@dataclass(frozen=True)
class Section:
    """One section a :class:`Template` always has.

    ``schema`` makes it structured: its content is an instance of the model, written as data and
    validated on every write. ``widget`` names the AG-UI custom renderer the canvas draws that data
    with (a plugin's ``renderers.custom[widget]``); without one the canvas shows the data as fields.
    """

    id: str
    title: str
    brief: str = ""
    schema: type[BaseModel] | None = None
    widget: str | None = None
    specialist: str | None = None

    def json_schema(self) -> dict[str, Any] | None:
        return self.schema.model_json_schema() if self.schema is not None else None


@dataclass(frozen=True)
class Template:
    """A kind of breakdown whose sections the application decides: every breakdown of it has them.

    ``description`` says when it applies (the model reads it; the slash menu shows the id).
    ``invocation`` is who may start one. ``extensible`` lets the model and the person add sections
    beyond the template's own; a template's own sections are never removed. ``instructions`` ride
    every turn of the breakdown's home conversation.
    """

    id: str
    title: str
    description: str
    sections: tuple[Section, ...]
    invocation: Invocation = "both"
    extensible: bool = False
    instructions: str = ""

    def section(self, key: str | None) -> Section | None:
        return next((s for s in self.sections if s.id == key), None) if key else None

    def wire(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "description": self.description,
            "invocation": self.invocation,
            "extensible": self.extensible,
        }


@dataclass(frozen=True)
class Catalog:
    """What the application offers: free mode (or not), its templates, its specialists."""

    free: Invocation | None = "both"
    templates: dict[str, Template] = field(default_factory=dict)
    specialists: dict[str, Specialist] = field(default_factory=dict)

    def template(self, template_id: str | None) -> Template | None:
        return self.templates.get(template_id) if template_id else None

    def spec(self, row: dict[str, Any], item: dict[str, Any]) -> Section | None:
        """The template section a section row stands for, or ``None`` (a free section)."""
        template = self.template(row.get("template"))
        return template.section(item.get("key")) if template else None

    def extensible(self, row: dict[str, Any]) -> bool:
        template = self.template(row.get("template"))
        return template.extensible if template else row.get("template") is None

    @property
    def offered_by_agent(self) -> bool:
        return agent_may(self.free) or any(agent_may(t.invocation) for t in self.templates.values())

    @property
    def offered_by_user(self) -> bool:
        return user_may(self.free) or any(user_may(t.invocation) for t in self.templates.values())


class SectionDraft(BaseModel):
    """One section as the model proposes it when it starts a free breakdown or adds a section."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(description="A short name for this section, e.g. 'Flights'.")
    brief: str = Field(
        description=(
            "What this section must find out or decide, with every constraint already known "
            "(dates, budget, preferences). A deep dive into the section starts from it."
        ),
    )
    content: str = Field(
        default="",
        description=(
            "What is already known or decided for this section, in markdown, from the conversation so "
            "far — the user's own preferences and constraints included. Empty when nothing is yet."
        ),
    )
    specialist: str | None = Field(
        default=None, description="The id of the specialist to run its deep dive, from the listed ones; null for none."
    )


class StructureError(ValueError):
    """Data that does not fit a structured section's schema; the message is written for the writer."""


def validate_data(spec: Section, data: Any) -> dict[str, Any]:
    """``data`` checked against the section's schema, as stored (JSON-ready), or :class:`StructureError`."""
    assert spec.schema is not None
    try:
        value = spec.schema.model_validate(data).model_dump(mode="json")
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(str(p) for p in e['loc']) or '(root)'}: {e['msg']}" for e in exc.errors())
        raise StructureError(f"The data does not fit section “{spec.title}”: {problems}") from exc
    if len(json.dumps(value)) > MAX_CONTENT:
        raise StructureError(f"The data for section “{spec.title}” is longer than {MAX_CONTENT} characters.")
    return value


def section(row: dict[str, Any], section_id: str) -> dict[str, Any] | None:
    """The breakdown's section with ``section_id``, or ``None``."""
    return next((s for s in row.get("sections", []) if s["id"] == section_id), None)


def wire(row: dict[str, Any], catalog: Catalog) -> dict[str, Any]:
    """The breakdown as the canvas reads it — the row minus its owner, with structure and specialists named."""
    template = catalog.template(row.get("template"))

    def wire_section(item: dict[str, Any]) -> dict[str, Any]:
        spec = catalog.spec(row, item)
        specialist = catalog.specialists.get(item.get("specialist") or "")
        return {
            **{k: item.get(k) for k in ("id", "key", "title", "brief", "status", "edited_by", "updated_at")},
            "content": item.get("content", ""),
            "data": item.get("data"),
            "fixed": spec is not None,
            "structure": (
                {"schema": spec.json_schema(), "widget": spec.widget}
                if spec is not None and spec.schema is not None
                else None
            ),
            "conversations": list(item.get("conversations", [])),
            "specialist": specialist.wire() if specialist else None,
        }

    return {
        "breakdown_id": row["breakdown_id"],
        "title": row["title"],
        "goal": row.get("goal", ""),
        "summary": row.get("summary", ""),
        "summary_edited_by": row.get("summary_edited_by"),
        "revision": row.get("revision", 1),
        "template": template.wire() if template else None,
        "extensible": catalog.extensible(row),
        "home_conversation_id": row["home_conversation_id"],
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "sections": [wire_section(item) for item in row.get("sections", [])],
    }


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


_BY_USER = " (written by the user — keep it, build on it)"


def render_shape(spec: Section) -> str:
    """A structured section's schema as the model reads it."""
    shape = json.dumps(spec.json_schema(), separators=(",", ":"))
    return f"structured — write it as `data` matching this JSON schema: {shape}"


def render_overview(row: dict[str, Any], catalog: Catalog, *, content_chars: int = 400) -> str:
    """The breakdown as prose for the model: goal, summary, and each section with its content.

    Content up to ``content_chars`` is shown as written; longer content is clipped, with a note that
    a rewrite (which replaces it whole) must read the whole breakdown first.
    """
    template = catalog.template(row.get("template"))
    head = f"Breakdown “{row['title']}” (breakdown id {row['breakdown_id']})"
    if template is not None:
        head += f", from the template {template.id} ({template.title})"
        if not template.extensible:
            head += " — its sections are fixed"
    lines = [head]
    if row.get("goal"):
        lines.append(f"Goal: {row['goal']}")
    if row.get("summary"):
        by_user = _BY_USER if row.get("summary_edited_by") == "user" else ""
        lines.append(f"Current summary{by_user}:\n{row['summary']}")
    lines.append("Sections:")
    for item in row.get("sections", []):
        spec = catalog.spec(row, item)
        head = f"- [{STATUS_LABEL.get(item['status'], item['status'])}] {item['title']} (section id {item['id']})"
        if item.get("specialist"):
            head += f", deep-dive specialist {item['specialist']}"
        if item.get("conversations"):
            head += f", {len(item['conversations'])} deep dive(s)"
        lines.append(head)
        lines.append(f"  Brief: {_clip(item.get('brief', ''), 300)}")
        if spec is not None and spec.schema is not None:
            lines.append(f"  Shape: {render_shape(spec)}")
            data = item.get("data")
            by_user = _BY_USER if data is not None and item.get("edited_by") == "user" else ""
            text = json.dumps(data, ensure_ascii=False) if data is not None else ""
            if not text:
                lines.append("  Data: (empty)")
            elif len(text) <= content_chars:
                lines.append(f"  Data{by_user}: {text}")
            else:
                lines.append(
                    f"  Data{by_user} (clipped — read the whole breakdown before rewriting it): "
                    f"{_clip(text, content_chars)}"
                )
            continue
        content = (item.get("content") or "").strip()
        by_user = _BY_USER if content and item.get("edited_by") == "user" else ""
        if not content:
            lines.append("  Content: (empty)")
        elif len(content) <= content_chars:
            body = "\n".join("    " + line for line in content.splitlines())
            lines.append(f"  Content{by_user}:\n{body}")
        else:
            lines.append(
                f"  Content{by_user} (clipped — read the whole breakdown before rewriting it): "
                f"{_clip(content, content_chars)}"
            )
    return "\n".join(lines)
