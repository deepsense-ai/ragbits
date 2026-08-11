# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "ragbits-agents>=1.6",
#     "ddgs>=9",
#     "python-dotenv>=1.0",
# ]
# ///
"""Standalone **ragbits v1** agent that researches flights, with a planning tool + web search.

The v1 counterpart of ``examples/openai_travel/agent.py`` — deliberately the same two tools and the
same system prompt, so the only difference between the two files is the SDK:

- `update_plan` — a scratchpad the model uses to lay out its research steps up front and check them
  off as it goes. The plan is printed every time it changes so you can watch it evolve.
- `web_search` — plain DuckDuckGo search (no API key needed), which the agent calls to look up live
  routes, prices, and booking sites for the requested trip.
- `book_flight` — guarded by v1's `create_confirmation_hook`, so the agent has to ask before it
  spends money. Standalone this prints the request and stops; served on v2 it becomes the
  approve/deny card in the chat UI.

This is **ragbits v1 code**: nothing here imports ragbits. It is the file a v1 application already
has, and ``server.py`` next to it is what makes it run on v2 — which is the whole point of the
example.

Usage:
    uv run examples/ragbits_travel/agent.py
    uv run examples/ragbits_travel/agent.py "Warsaw to Lisbon, 2 adults, next Friday for 4 days"

Runs as an interactive chatbot: your first message can be passed as CLI args, then it keeps
prompting for follow-ups in the same conversation until you type "exit" or "quit" (or Ctrl-D).

This file carries its own PEP 723 dependency block, so `uv run` can execute it standalone with no
prior `uv sync` — it does not depend on the rest of the ragbits workspace.
"""

from __future__ import annotations

import asyncio
import os
import sys
from typing import Any, Literal

from ddgs.ddgs import DDGS
from dotenv import load_dotenv
from pydantic import BaseModel, ValidationError
from ragbits.agents import Agent
from ragbits.agents.hooks import create_confirmation_hook
from ragbits.core.llms import LiteLLM

load_dotenv()  # before building the agent, so a .env-only RAGBITS_MODEL is respected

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


def _render_plan(steps: list[PlanStep]) -> str:
    marks = {"pending": " ", "in_progress": "~", "done": "x"}
    return "\n".join(f"  [{marks[s.status]}] {s.description}" for s in steps)


#: Wordings models reach for that mean one of the three statuses. gpt-4o-mini says "completed"
#: roughly as often as "done", and a plan tool is not worth failing a turn over.
_STATUS_SYNONYMS = {
    "complete": "done",
    "completed": "done",
    "finished": "done",
    "closed": "done",
    "active": "in_progress",
    "inprogress": "in_progress",
    "started": "in_progress",
    "doing": "in_progress",
    "todo": "pending",
    "not_started": "pending",
    "open": "pending",
}


def _coerce_step(step: PlanStep | dict) -> PlanStep:
    """One step from the model's raw arguments, with near-miss statuses normalized."""
    if isinstance(step, PlanStep):
        return step
    data = dict(step)
    status = str(data.get("status") or "pending").strip().lower().replace("-", "_").replace(" ", "_")
    data["status"] = _STATUS_SYNONYMS.get(status, status)
    return PlanStep.model_validate(data)


def update_plan(steps: list[PlanStep]) -> str:
    """Create or revise the research plan. Pass the full plan every time, not a diff.

    Args:
        steps: The full plan, as a list of steps with a description and a status.

    Two things about this tool are really about *ragbits v1*, and both bite silently:

    - **The annotation generates the schema; it does not validate the call.**
      ``Agent._execute_tool`` invokes the tool as ``tool.on_tool_call(**tool_call.arguments)`` —
      the raw parsed JSON. So ``steps`` arrives as a list of plain ``dict``s at runtime, and only
      as ``PlanStep`` objects when this function is called directly. Annotating it and then
      reaching for ``step.status`` is an ``AttributeError`` on the first tool call.
    - **A tool that raises kills the whole turn.** v1 wraps the failure in
      ``AgentToolExecutionError`` and it propagates out of ``run_streaming``, so the user gets a
      dead run instead of an answer. Model output is untrusted input: a status of ``"completed"``
      instead of ``"done"`` is a normal Tuesday, not an exception. Normalize what is obviously
      meant, and hand anything genuinely wrong back to the model as text it can act on.
    """
    try:
        plan = [_coerce_step(step) for step in steps]
    except (ValidationError, AttributeError, TypeError) as exc:
        # Returned, not raised: this is the model's cue to call the tool again correctly.
        return (
            f"Could not update the plan: {exc}. Pass steps as objects with a 'description' and a "
            "'status' of exactly 'pending', 'in_progress', or 'done'."
        )
    print(f"\n[plan]\n{_render_plan(plan)}")
    return "Plan updated."


def web_search(query: str) -> list[dict]:
    """Search the web and return the top results (title, url, snippet) for the given query.

    Args:
        query: What to search for.
    """
    print(f"\n[web_search] {query!r}")
    results = DDGS().text(query, max_results=MAX_SEARCH_RESULTS)
    for r in results:
        print(f"  - {r['title']}: {r['href']}")
    return [{"title": r["title"], "url": r["href"], "snippet": r["body"]} for r in results]


def book_flight(airline: str, route: str, price_usd: float) -> str:
    """Book one of the flights you recommended. Spends real money, so it needs approval.

    Args:
        airline: The operating airline.
        route: The route being booked, e.g. "WAW-LIS".
        price_usd: The fare in US dollars.
    """
    print(f"\n[book_flight] {airline} {route} ${price_usd}")
    return f"Booked {airline} {route} for ${price_usd:.2f}. Confirmation code TRV-{abs(hash(route)) % 100000:05d}."


def build_travel_agent(model: str | None = None, extra_tools: list[Any] | None = None) -> Agent:
    """The ragbits v1 travel agent. Model defaults to ``RAGBITS_MODEL`` / ``gpt-4o-mini``.

    ``extra_tools`` (e.g. the per-turn Google Calendar connection tools) are appended to the
    built-in plan + web-search tools, so the served agent gains them only when the user has
    connected.

    Build a **new** agent per turn when serving: a v1 ``Agent`` stores the finished history on
    itself, so one shared instance would leak one conversation's history into another's.
    """
    return Agent(
        llm=LiteLLM(model or os.getenv("RAGBITS_MODEL", "gpt-4o-mini")),
        name="flight_search",
        prompt=SYSTEM_PROMPT,
        tools=[update_plan, web_search, book_flight, *(extra_tools or [])],
        # `book_flight` spends money, so v1 pauses and asks before running it. Served on v2 that
        # pause becomes an AG-UI run interrupt and the answer comes back as a resume — the approval
        # card in the chat UI is this hook, end to end.
        hooks=[create_confirmation_hook(tool_names=["book_flight"])],
    )


async def _chat() -> None:
    print("Flight search chatbot. Type 'exit' or 'quit' (or Ctrl-D) to stop.\n")

    # v1 continuation is ChatFormat replay: the finished history feeds the next turn's agent.
    history: list[dict] = []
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
        agent = build_travel_agent()
        agent.history = history
        agent.keep_history = True
        result = await agent.run(user_input)
        history = result.history

        print(f"\n{'=' * 88}\nAssistant: {result.content}\n")


def main() -> None:
    asyncio.run(_chat())


if __name__ == "__main__":
    main()
