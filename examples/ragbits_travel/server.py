"""Serve the **ragbits v1** flight-search agent from ``agent.py`` through the ragbits AG-UI server.

The point of this example is what is *not* here: ``agent.py`` is untouched v1 code — v1 imports,
v1 tools, a v1 ``Agent``. This file is the only thing that changes when a v1 app moves to v2, and
it is deliberately the same shape as ``examples/openai_travel/server.py``:
``@app.agent(framework="ragbits")`` registers a plain async-generator function that yields the
items ``Agent.run_streaming(...)`` produces and terminates by yielding the ``AgentResultStreaming``
handle; ``rb2-adapters-ragbits`` translates that to AG-UI, streams it over SSE, and harvests the
agent memory + usage for persistence.

Connections are declared and attached exactly as in the OpenAI and Pydantic examples — the same
``conns.add`` + ``conns.tools(GoogleCalendarTools)`` lines, the same shared tool class. The only
SDK-specific step is the one line the agent function calls to render them
(``build_tools`` -> ragbits ``Tool``s). This is the write-once-runs-on-every-SDK
property, now including ragbits v1.

Two v1-specific rules the adapter cannot enforce for you, both handled below:

- **build the agent inside the function.** A v1 ``Agent`` writes its finished history back onto
  itself and mutates a ``Prompt``-instance prompt in place, so one shared instance serving
  concurrent conversations leaks one user's history into another's.
- **terminate by yielding the handle.** v1 has no result-bearing terminal event, so the handle is
  the only place the turn's memory and usage exist.
- **pass ``run_context()``.** v1 reads tool approvals off the run context, so a function that
  builds its own bare one — or passes none — asks the same confirmation on every turn.

``prepare_agent`` does the rest: it injects the turn's stored history and sets ``keep_history``,
which is what makes the conversation remember.

Run (workspace venv — no database service needed; storage is an embedded file created on first run):

    uv run examples/ragbits_travel/server.py

then start the frontend (``cd channels/web && npm run dev:chat``) and chat at http://localhost:5173.
Needs ``OPENAI_API_KEY`` (LiteLLM routes ``gpt-4o-mini`` by default; override with ``RAGBITS_MODEL``).

Or just run ``mise r examples:ragbits-travel`` to start both at once.
"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import rb2

# Runnable as a script: examples/ragbits_travel/ is sys.path[0], so `agent` imports as a sibling.
from agent import build_travel_agent
from rb2.adapters.ragbits import build_tools, prepare_agent, run_context
from rb2.connections import GOOGLE, OAuth2Resolver, connections
from rb2.connections.config import google_client_id, google_client_secret

# GoogleCalendarTools is shared verbatim across the travel examples — add examples/_shared to the path.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "_shared"))

from calendar_tools import GoogleCalendarTools  # noqa: E402  # ty: ignore[unresolved-import]

app = rb2.create_app()

# Identical to the OpenAI example: one optional capability the user opts into from the widget.
# Connecting it grants the Google Calendar scope (incremental authorization) and unlocks
# GoogleCalendarTools for this user's turns; until then the agent simply has no calendar tools.
# Google is optional here, and "optional" has to mean the server still starts without it: the
# framework validates every declared connection at boot, so declaring a Google connection with no
# GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET fails the build outright. Check once, up front, and simply
# do not declare the capability when its provider is unconfigured — nothing is registered, and the
# turn's capability set simply carries no calendar tools.
GOOGLE_CONFIGURED = bool(google_client_id() and google_client_secret())

if GOOGLE_CONFIGURED:
    conns = connections()
    conns.add(
        "google-calendar",
        display_name="Google Calendar",
        description="Let the assistant add and cancel calendar events for your trips.",
        resolver=OAuth2Resolver(
            provider=GOOGLE,
            scopes=["https://www.googleapis.com/auth/calendar.events"],
            scope_kind="user",
        ),
    )
    conns.tools("google-calendar")(GoogleCalendarTools)
    app.use(conns)
else:
    conns = None
    print(
        "NOTE: GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET are not set — the Google Calendar connection\n"
        "      is disabled and the agent runs without calendar tools. Set them in .env to enable it.",
        flush=True,
    )


@app.agent(name="flight_search", framework="ragbits")
async def flight_search(
    user_input: str,
    agui_history: list[Any],
    agent_history: list[dict],  # the v1 ChatFormat this conversation continues from
    user_context: rb2.UserContext,
    settings: dict,
) -> AsyncIterator[Any]:
    """One turn of the flight-search agent, as a native ragbits v1 item stream.

    Calendar tools are attached per turn, only when the current user has connected Google Calendar —
    the framework resolved the grant + refreshed the token before this function ran, and
    ``build_tools()`` renders this turn's capability set as ready-to-use v1 tools.
    """
    tools = build_tools()
    agent = prepare_agent(build_travel_agent(extra_tools=tools), agent_history)
    # run_context() carries any approval the user just gave for a confirmation-guarded tool
    # (`book_flight`). Without it the agent would ask the same question on every turn.
    handle = agent.run_streaming(user_input, context=run_context())
    async for item in handle:
        yield item
    yield handle  # terminate by yielding the handle (the adapter reads memory/usage off it)


app.set_welcome(
    title="Where are we flying?",
    message="I search flights, compare fares, and plan the trip step by step — watch the plan build as I work.",
)
app.set_conversation_starters(
    [
        "Find me a flight from Warsaw to Tokyo next month",
        "What's the cheapest way to get to Lisbon this weekend?",
        "Plan a two-city Europe trip under $800",
    ]
)
app.set_themes(["default", "ragbits", "ragbits-dark"], default="default")


if __name__ == "__main__":
    app.run()
