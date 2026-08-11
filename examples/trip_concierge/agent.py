# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "pydantic-ai-slim[openai,anthropic]>=2.1.0,<3",
#     "ddgs>=9",
#     "python-dotenv>=1.0",
# ]
# ///
"""Standalone Pydantic AI trip concierge — the agent half of the master example.

One conversation plans a whole trip. The pieces, each of which the served twin
(``server.py``) surfaces through a framework feature:

- ``concierge_agent`` — the conversation's main agent. Its tools:
  - ``update_plan`` (``@tool``, reads deps) — the "plan before acting" scratchpad; served, the
    ``plan_tool`` frontend plugin folds its calls into a live plan card.
  - ``web_search`` (shared plain tool) — DuckDuckGo, no API key.
  - ``save_itinerary`` (``@tool_plain``) — delivers the finished itinerary as a downloadable
    markdown file via ``rb2.emit_artifact``; standalone it just prints what would ship.
- ``researcher_agent`` — a structured-output (``ResearchFindings``) subagent run once per
  research dimension (flights / stays / activities). The first message of a conversation fans
  these out in parallel; served, the fan-out renders as a live subagent-progress card.
- three tiny classifier agents (``intent`` / ``topic`` / ``stage``) — closed-label taxonomies
  the server wires up as write-time ``Annotator``s (before- and after-phase). Standalone they
  are importable but unused.

Usage:
    uv run examples/trip_concierge/agent.py
    uv run examples/trip_concierge/agent.py "10 days in Japan in October, two of us, mid budget"

Runs as an interactive chatbot: the first message triggers the research fan-out, follow-ups
continue the same conversation until you type "exit" or "quit" (or hit Ctrl-D).

This file carries its own PEP 723 dependency block, so `uv run` can execute it standalone with no
prior `uv sync` — it does not depend on the rest of the ragbits workspace.
"""

from __future__ import annotations

import asyncio
import os
import sys
from dataclasses import dataclass, field
from typing import Literal, get_args

from ddgs.ddgs import DDGS
from dotenv import load_dotenv
from pydantic import BaseModel
from pydantic_ai import Agent, RunContext
from pydantic_ai.agent import AgentRunResult

load_dotenv()  # before constructing the Agents below, so a .env-only PYDANTIC_AI_MODEL is respected

MODEL = os.getenv("PYDANTIC_AI_MODEL", "openai:gpt-4o-mini")
MAX_SEARCH_RESULTS = 5

# Served, produced files ride out as downloadable artifacts (@nb/adr/0011). Standalone there is no
# serving layer to carry them, so the fallback just shows what would be delivered.
try:
    from rb2.serve import emit_artifact
except ImportError:  # standalone `uv run` — no workspace, so just show what would be delivered.

    def emit_artifact(name: str, data: bytes, mime_type: str) -> None:
        print(f"\n[artifact] {name} ({mime_type}, {len(data)} bytes)\n{data.decode('utf-8', 'replace')}")


# --------------------------------------------------------------------------------------------------
# The concierge — the conversation's main agent
# --------------------------------------------------------------------------------------------------

SYSTEM_PROMPT = """\
You are a trip-planning concierge: flights, places to stay, things to do, budgets, and logistics.

Work method, every request:
1. Call `update_plan` first with a short list of concrete steps for how you will handle this \
request. Call it again whenever you finish or revise a step, passing the full updated plan.
2. When a research brief is included in the message, build on it instead of re-searching; use \
`web_search` to fill gaps or verify anything stale. Otherwise search yourself — several queries \
(different phrasing, specific airlines or districts, nearby airports) before answering.
3. Answer concretely: named options with approximate prices and the source URL for each. If the \
search results are inconclusive, say so plainly instead of inventing numbers.

When the user asks for the itinerary as a file (or to export/save it), render the full itinerary \
as clean markdown and call `save_itinerary` exactly once with a short kebab-case `.md` filename — \
do not paste the whole file into the chat as well.

If the user attached a document (notes, a booking confirmation, a packing list), read it and fold \
it into your planning. If calendar tools are available, use them only when the user asks to put \
something on their calendar.
"""


class PlanStep(BaseModel):
    description: str
    status: Literal["pending", "in_progress", "done"] = "pending"


@dataclass
class TripDeps:
    plan: list[PlanStep] = field(default_factory=list)


def _render_plan(steps: list[PlanStep]) -> str:
    marks = {"pending": " ", "in_progress": "~", "done": "x"}
    return "\n".join(f"  [{marks[s.status]}] {s.description}" for s in steps)


def web_search(query: str) -> list[dict]:
    """Search the web and return the top results (title, url, snippet) for the given query."""
    print(f"\n[web_search] {query!r}")
    results = DDGS().text(query, max_results=MAX_SEARCH_RESULTS)
    for r in results:
        print(f"  - {r['title']}: {r['href']}")
    return [{"title": r["title"], "url": r["href"], "snippet": r["body"]} for r in results]


concierge_agent = Agent(
    MODEL,
    deps_type=TripDeps,
    instructions=SYSTEM_PROMPT,
    tools=[web_search],
)


@concierge_agent.tool
def update_plan(ctx: RunContext[TripDeps], steps: list[PlanStep]) -> str:
    """Create or revise the working plan. Pass the full plan every time, not a diff."""
    ctx.deps.plan = steps
    print(f"\n[plan]\n{_render_plan(steps)}")
    return "Plan updated."


@concierge_agent.tool_plain
def save_itinerary(filename: str, markdown: str) -> str:
    """Deliver the finished itinerary as a downloadable markdown file. Call at most once per reply,
    and only when the user asked for the itinerary as a file."""
    emit_artifact(filename, markdown.encode("utf-8"), "text/markdown")
    return f"Delivered {filename} ({len(markdown)} characters)."


# --------------------------------------------------------------------------------------------------
# The researchers — one structured-output subagent run per dimension, fanned out in parallel
# --------------------------------------------------------------------------------------------------

RESEARCH_DIMENSIONS = {
    "flights": "Flights & getting there",
    "stays": "Where to stay",
    "activities": "Things to do",
}

RESEARCHER_INSTRUCTIONS = """\
You are a focused travel researcher. You are given one trip request and ONE dimension of it to
research (getting there, accommodation, or activities). Use `web_search` — several queries if
needed — and return only findings for your dimension: a one-line headline, 3-5 concrete
highlights (named options with approximate prices where you found them), and the source URLs you
actually used. If results are thin, say so in the headline rather than padding the highlights.
"""


class ResearchFindings(BaseModel):
    headline: str
    highlights: list[str]
    sources: list[str]


researcher_agent = Agent(
    MODEL,
    output_type=ResearchFindings,
    instructions=RESEARCHER_INSTRUCTIONS,
    tools=[web_search],
)


def researcher_prompt(dimension: str, request: str) -> str:
    return f"Trip request: {request}\n\nYour dimension: {RESEARCH_DIMENSIONS[dimension]}"


async def research_dimension(dimension: str, request: str) -> tuple[str, AgentRunResult | None]:
    """Run one researcher, tagging its result with the dimension so completions stay identifiable.

    Catches its own failure and returns ``(dimension, None)`` so a caller consuming results as they
    complete can flip that row to failed the instant this researcher dies — a failed dimension
    degrades the answer, never the turn.
    """
    try:
        return dimension, await researcher_agent.run(researcher_prompt(dimension, request))
    except Exception:  # noqa: BLE001 — a failed source degrades the brief, not the turn
        return dimension, None


def findings_brief(findings: dict[str, ResearchFindings]) -> str:
    """The fan-out's combined findings, rendered as the markdown brief handed to the concierge."""
    sections = []
    for dimension, f in findings.items():
        highlights = "\n".join(f"- {h}" for h in f.highlights)
        sources = "\n".join(f"- {s}" for s in f.sources)
        sections.append(f"## {RESEARCH_DIMENSIONS[dimension]}\n{f.headline}\n{highlights}\nSources:\n{sources}")
    return "\n\n".join(sections)


def concierge_brief(request: str, findings: dict[str, ResearchFindings]) -> str:
    """The first-turn concierge prompt: the user's request plus the researchers' brief."""
    return (
        f"{request}\n\n"
        "Background researchers already gathered these findings — build on them:\n\n"
        f"{findings_brief(findings)}"
    )


# --------------------------------------------------------------------------------------------------
# The classifiers — closed-label taxonomies the server wires up as write-time Annotators
# --------------------------------------------------------------------------------------------------

IntentLabel = Literal["plan_trip", "refine_trip", "logistics", "smalltalk"]
INTENT_LABELS: tuple[str, ...] = get_args(IntentLabel)

INTENT_INSTRUCTIONS = """\
Classify the intent of ONE user message in a trip-planning chat. Labels:
- plan_trip: asks to plan a trip (or a new trip) from scratch — destination research from zero.
- refine_trip: adjusts or continues a plan already in motion (dates, budget, swap a hotel).
- logistics: a narrow practical question — visas, transfers, packing, calendars, files.
- smalltalk: greetings, thanks, or anything that is not trip planning.
Answer with exactly one label.
"""

TopicLabel = Literal["flights", "stays", "activities", "budget", "food", "visas", "other"]
TOPIC_LABELS: tuple[str, ...] = get_args(TopicLabel)

TOPIC_INSTRUCTIONS = """\
Label which trip aspects a planning conversation currently covers. Pick one main topic (the
aspect most of the recent discussion is about) and any additional topics genuinely discussed —
not merely mentioned in passing. Use "other" only when nothing else fits.
"""

StageLabel = Literal["dreaming", "comparing", "deciding", "booked"]
STAGE_LABELS: tuple[str, ...] = get_args(StageLabel)

STAGE_INSTRUCTIONS = """\
Judge how far along a trip-planning conversation is. Labels:
- dreaming: no concrete destination or dates yet — still exploring ideas.
- comparing: concrete options are on the table and being weighed against each other.
- deciding: the user has converged on a choice and is working out the final details.
- booked: the user says something is actually booked or purchased.
Answer with exactly one label.
"""


class TopicClassification(BaseModel):
    main_topic: TopicLabel
    additional_topics: list[TopicLabel] = []


_intent_agent = Agent(MODEL, output_type=IntentLabel, instructions=INTENT_INSTRUCTIONS)
_topic_agent = Agent(MODEL, output_type=TopicClassification, instructions=TOPIC_INSTRUCTIONS)
_stage_agent = Agent(MODEL, output_type=StageLabel, instructions=STAGE_INSTRUCTIONS)


async def classify_intent(message: str) -> str:
    """Label ONE user message — a per-message, before-phase dimension."""
    return (await _intent_agent.run(message)).output


async def classify_topics(conversation: str) -> list[str]:
    """Ranked topic labels for the whole conversation, main first — an after-phase dimension."""
    output = (await _topic_agent.run(conversation)).output
    return [output.main_topic, *(t for t in output.additional_topics if t != output.main_topic)]


async def classify_stage(conversation: str) -> str:
    """How far along the planning is — an after-phase dimension the epilogue reacts to."""
    return (await _stage_agent.run(conversation)).output


# --------------------------------------------------------------------------------------------------
# Standalone chatbot
# --------------------------------------------------------------------------------------------------


async def chat() -> None:
    print("Trip concierge. Type 'exit' or 'quit' (or Ctrl-D) to stop.\n")

    deps = TripDeps()
    message_history = []
    pending_input = " ".join(sys.argv[1:])
    first_turn = True

    while True:
        if pending_input:
            user_input, pending_input = pending_input, ""
        else:
            try:
                user_input = input("You: ").strip()
            except EOFError:
                print()
                break

        if not user_input:
            continue
        if user_input.lower() in {"exit", "quit"}:
            break

        print(f"\n{'=' * 88}")
        if first_turn:
            # The same fan-out the server renders as a live subagent card, printed instead.
            print("[research] fanning out:", ", ".join(RESEARCH_DIMENSIONS.values()))
            results = await asyncio.gather(*(research_dimension(d, user_input) for d in RESEARCH_DIMENSIONS))
            findings = {d: r.output for d, r in results if r is not None}
            for dimension, f in findings.items():
                print(f"[research] {dimension}: {f.headline}")
            prompt = concierge_brief(user_input, findings) if findings else user_input
            first_turn = False
        else:
            prompt = user_input

        result = await concierge_agent.run(prompt, deps=deps, message_history=message_history)
        message_history = result.all_messages()

        print(f"\n{'=' * 88}\nAssistant: {result.output}\n")


if __name__ == "__main__":
    asyncio.run(chat())
