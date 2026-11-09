"""The planner's words as values: a plan, its workstreams, and the specialists an application offers.

A **plan** is the canvas: a title, a goal, a running summary, and one **workstream** — a *section*
on the canvas — per bigger chunk of the work (flights, hotels, visas for a trip). It belongs to the
person who made it and is anchored to the conversation it was made in — its *home conversation*.

The home conversation fills the sections: as the person talks with the model there, it writes each
section's content (its **findings**). A section the home conversation cannot do justice to gets a
**deep dive** — a conversation of its own, its *workstream conversation*, started from the canvas,
which writes back to the same section. The person can edit every section, and the plan's title, goal
and summary, on the canvas directly; ``edited_by`` remembers who wrote a section's content last, so
the model builds on the person's own words instead of overwriting them.

A **specialist** is how an application makes a workstream conversation an expert on its kind of
work: a name, a line on when it applies, and the instructions the model is given in every turn of
a workstream run by it. The application declares them (``extension(specialists=[...])``); the plan's
author picks one per workstream.

Rows are plain dicts (the store's shape); these helpers are the one place that reads them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

#: A workstream's progress, in the order the canvas groups them.
Status = Literal["todo", "in_progress", "blocked", "done"]
STATUSES: tuple[str, ...] = ("todo", "in_progress", "blocked", "done")
STATUS_LABEL = {"todo": "To do", "in_progress": "In progress", "blocked": "Blocked", "done": "Done"}

#: How long the model's own text may be in each field: a tool result and a context block carry it.
MAX_TITLE = 120
MAX_BRIEF = 4_000
MAX_SUMMARY = 20_000
MAX_FINDINGS = 20_000
#: How many workstreams one plan holds — a canvas, not a backlog.
MAX_WORKSTREAMS = 24


@dataclass(frozen=True)
class Specialist:
    """An expert a workstream conversation can be run by.

    ``id`` is what a plan stores and the model names (``[a-z0-9_-]``); ``description`` says when it
    applies, for the model choosing one; ``instructions`` ride the system prompt of every turn of a
    workstream run by it.
    """

    id: str
    title: str
    description: str
    instructions: str

    def wire(self) -> dict[str, str]:
        """What the canvas shows: never the instructions, which are the application's prompt."""
        return {"id": self.id, "title": self.title, "description": self.description}


class WorkstreamDraft(BaseModel):
    """One workstream as the model proposes it in ``create_plan`` or ``add_workstream``."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(description="A short name for this section of the plan, e.g. 'Flights'.")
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


def workstream(row: dict[str, Any], workstream_id: str) -> dict[str, Any] | None:
    """The plan's workstream with ``workstream_id``, or ``None``."""
    return next((w for w in row.get("workstreams", []) if w["id"] == workstream_id), None)


def wire(row: dict[str, Any], specialists: dict[str, Specialist]) -> dict[str, Any]:
    """The plan as the canvas reads it — the row minus its owner, with each specialist named."""
    return {
        "plan_id": row["plan_id"],
        "title": row["title"],
        "goal": row.get("goal", ""),
        "summary": row.get("summary", ""),
        "summary_edited_by": row.get("summary_edited_by"),
        "revision": row.get("revision", 1),
        "home_conversation_id": row["home_conversation_id"],
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "workstreams": [
            {
                **{k: w.get(k) for k in ("id", "title", "brief", "status", "findings", "edited_by", "updated_at")},
                "conversations": list(w.get("conversations", [])),
                "specialist": specialists[w["specialist"]].wire() if w.get("specialist") in specialists else None,
            }
            for w in row.get("workstreams", [])
        ],
    }


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


_BY_USER = " (written by the user — keep it, build on it)"


def render_overview(row: dict[str, Any], *, findings_chars: int = 400) -> str:
    """The plan as prose for the model: goal, summary, and each section with its content.

    A section's content up to ``findings_chars`` is shown as written; longer content is clipped,
    with a note that a rewrite (which replaces it whole) must read the whole plan first.
    """
    lines = [f"Plan “{row['title']}” (plan id {row['plan_id']})"]
    if row.get("goal"):
        lines.append(f"Goal: {row['goal']}")
    if row.get("summary"):
        by_user = _BY_USER if row.get("summary_edited_by") == "user" else ""
        lines.append(f"Current summary{by_user}:\n{row['summary']}")
    lines.append("Sections:")
    for w in row.get("workstreams", []):
        head = f"- [{STATUS_LABEL.get(w['status'], w['status'])}] {w['title']} (workstream id {w['id']})"
        if w.get("specialist"):
            head += f", deep-dive specialist {w['specialist']}"
        if w.get("conversations"):
            head += f", {len(w['conversations'])} deep dive(s)"
        lines.append(head)
        lines.append(f"  Brief: {_clip(w.get('brief', ''), 300)}")
        findings = (w.get("findings") or "").strip()
        by_user = _BY_USER if findings and w.get("edited_by") == "user" else ""
        if not findings:
            lines.append("  Content: (empty)")
        elif len(findings) <= findings_chars:
            body = "\n".join("    " + line for line in findings.splitlines())
            lines.append(f"  Content{by_user}:\n{body}")
        else:
            lines.append(
                f"  Content{by_user} (clipped — read the whole plan before rewriting it): "
                f"{_clip(findings, findings_chars)}"
            )
    return "\n".join(lines)
