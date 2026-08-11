# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "pydantic-ai-slim[openai,anthropic]>=2.1.0,<3",
#     "ddgs>=9",
#     "python-dotenv>=1.0",
# ]
# ///
"""Standalone Pydantic AI agent that researches flights, with a planning tool + web search.

Two tools do all the work:
- `update_plan` — a scratchpad the model uses to lay out its research steps up front and check
  them off as it goes, the same "plan before acting" pattern multi-step agents rely on. The plan
  is printed every time it changes so you can watch it evolve.
- `web_search` — plain DuckDuckGo search (no API key needed), which the agent calls to look up
  live routes, prices, and booking sites for the requested trip.

Usage:
    uv run examples/pydantic_travel/agent.py
    uv run examples/pydantic_travel/agent.py "Warsaw to Lisbon, 2 adults, next Friday for 4 days"

Runs as an interactive chatbot: your first message can be passed as CLI args, then it keeps
prompting for follow-ups (refine dates, ask about a different route, etc.) in the same
conversation until you type "exit" or "quit" (or hit Ctrl-D).

This file carries its own PEP 723 dependency block, so `uv run` can execute it standalone with no
prior `uv sync` — it does not depend on the rest of the ragbits workspace.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from typing import Literal

from ddgs.ddgs import DDGS
from dotenv import load_dotenv
from pydantic import BaseModel
from pydantic_ai import Agent, RunContext

load_dotenv()  # before constructing Agent below, so a .env-only PYDANTIC_AI_MODEL is respected

MAX_SEARCH_RESULTS = 5

SYSTEM_PROMPT = """\
You are a flight-search research assistant.

Work in two phases for every request:
1. Call `update_plan` first with a short list of concrete steps for how you will research this \
request (e.g. clarify route/dates, search flight options, compare prices, pick recommendations). \
Call it again whenever you finish or revise a step, passing the full updated plan.
2. Call `web_search` to find real flight options, prices, and booking sites for the requested \
route and dates. Run several searches if needed (different phrasing, specific airlines, nearby \
airports) before answering.

Finish with a concise recommendation: 2-3 flight options with approximate price, airline, and \
routing, plus the source URL for each. If the web search results are inconclusive, say so plainly \
instead of inventing numbers.
"""


class PlanStep(BaseModel):
    description: str
    status: Literal["pending", "in_progress", "done"] = "pending"


@dataclass
class FlightSearchDeps:
    plan: list[PlanStep] = field(default_factory=list)


def _render_plan(steps: list[PlanStep]) -> str:
    marks = {"pending": " ", "in_progress": "~", "done": "x"}
    return "\n".join(f"  [{marks[s.status]}] {s.description}" for s in steps)


flight_agent = Agent(
    os.getenv("PYDANTIC_AI_MODEL", "openai:gpt-4o-mini"),
    deps_type=FlightSearchDeps,
    instructions=SYSTEM_PROMPT,
)


@flight_agent.tool
def update_plan(ctx: RunContext[FlightSearchDeps], steps: list[PlanStep]) -> str:
    """Create or revise the research plan. Pass the full plan every time, not a diff."""
    ctx.deps.plan = steps
    print(f"\n[plan]\n{_render_plan(steps)}")
    return "Plan updated."


@flight_agent.tool_plain
def web_search(query: str) -> list[dict]:
    """Search the web and return the top results (title, url, snippet) for the given query."""
    print(f"\n[web_search] {query!r}")
    results = DDGS().text(query, max_results=MAX_SEARCH_RESULTS)
    for r in results:
        print(f"  - {r['title']}: {r['href']}")
    return [{"title": r["title"], "url": r["href"], "snippet": r["body"]} for r in results]


def main() -> None:
    print("Flight search chatbot. Type 'exit' or 'quit' (or Ctrl-D) to stop.\n")

    deps = FlightSearchDeps()
    message_history = []
    pending_input = " ".join(sys.argv[1:])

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
        result = flight_agent.run_sync(user_input, deps=deps, message_history=message_history)
        message_history = result.all_messages()

        print(f"\n{'=' * 88}\nAssistant: {result.output}\n")


if __name__ == "__main__":
    main()
