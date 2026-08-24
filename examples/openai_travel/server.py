"""Serve the OpenAI flight-search agent from ``agent.py`` through the ragbits AG-UI server.

The OpenAI counterpart of ``examples/pydantic_travel/server.py``, and deliberately the *same shape*:
``@app.agent(framework="openai_agents")`` registers a plain async-generator function that yields the
SDK's native ``Runner.run_streamed(...).stream_events()`` and terminates by yielding the
``RunResultStreaming`` handle; ``rb2-adapters-openai`` (``OpenAIFunctionAdapter``) translates
that to AG-UI, streams it over SSE, and harvests the agent memory + usage for persistence.

Connections are declared and attached exactly as in the Pydantic example — the same
``conns.add`` + ``conns.tools(GoogleCalendarTools)`` lines, the same shared tool class. The
only SDK-specific step is the one line the agent function calls to render them
(``build_tools`` -> OpenAI function tools), because the agent function is inherently
SDK-specific. This is the write-once-runs-on-every-SDK property, demonstrated end to end.

Run (workspace venv — no database service needed; storage is an embedded file created on first run):

    uv run examples/openai_travel/server.py

then start the frontend (``cd frontend && npm run dev:chat``) and chat at http://localhost:5173.
Needs ``OPENAI_API_KEY``. The model defaults to ``gpt-4o-mini`` (override with ``OPENAI_AGENTS_MODEL``).

Or just run ``mise r examples:openai-travel`` to start both at once.
"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import rb2

# Runnable as a script: examples/openai_travel/ is sys.path[0], so `agent` imports as a sibling.
from agent import build_travel_agent
from agents import Runner
from rb2.auth import auth
from rb2.auth.config import google_client_id, google_client_secret
from rb2.connections.config import google_client_id, google_client_secret

# GoogleCalendarTools is shared verbatim across the travel examples — add examples/_shared to the path.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "_shared"))

from calendar_tools import GoogleCalendarTools  # noqa: E402  # ty: ignore[unresolved-import]

app = rb2.create_app()

# Identical to the Pydantic example: one optional capability the user opts into from the widget.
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


@app.agent(name="flight_search", framework="openai_agents")
async def flight_search(
    user_input: str,
    agui_history: list[Any],
    agent_history: list,  # the SDK's opaque input-item list; kept loose like OpenAIAgentAdapter._stream
    user_context: rb2.UserContext,
    settings: dict,
) -> AsyncIterator[Any]:
    """One turn of the flight-search agent, as a native OpenAI Agents SDK event stream.

    Calendar tools are attached per turn, only when the current user has connected Google Calendar —
    the framework resolved the grant + refreshed the token before this function ran, and
    ``build_tools()`` renders this turn's capability set as ready-to-use function tools.
    """
    tools = build_tools()
    agent = build_travel_agent(extra_tools=tools)
    # OpenAI continuation is input-list replay: the adapter hands back the prior items as
    # agent_history; append the new user turn and let the adapter harvest the updated list for memory.
    input_items = [*agent_history, {"role": "user", "content": user_input}] if user_input else list(agent_history)
    result = Runner.run_streamed(agent, input_items)
    async for event in result.stream_events():
        yield event
    yield result  # terminate by yielding the RunResultStreaming handle (the adapter reads memory/usage off it)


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
app.set_themes(["deepsense", "deepsense-dark", "default"], default="ragbits")


if __name__ == "__main__":
    app.run()
