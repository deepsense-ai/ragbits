"""Serve the flight-search agent from ``agent.py`` through the ragbits AG-UI server.

This is the "bring your own agent" flow end to end:

1. ``rb2.create_app()`` builds the application; ``@app.agent`` registers a plain
   async-generator function as an agent. It receives the turn's ``user_input``, the frontend's
   replayed ``agui_history``, the conversation's framework-native ``agent_history`` (here: a
   Pydantic AI ``ModelMessage`` list restored from the embedded database), the ``user_context``
   (tenant/conversation/run ids + forwardedProps), and the UI's ``settings``.
2. The function yields the *native* Pydantic AI event stream (``Agent.run_stream_events``); the
   ``rb2-adapters-pydantic`` package translates it to AG-UI events, streams them over SSE,
   and captures the new agent memory + usage for persistence.
3. The ``app.set_*`` calls configure what the frontend renders — the welcome header, the
   conversation-starter chips, and the theme switcher's options that the
   chat store enables — all served from ``GET /api/config``.
4. ``app.run()`` serves it on the same API the ragbits frontend speaks (default :8100).

Run (workspace venv — no database service needed; storage is an embedded file created on first run):

    uv run examples/pydantic_travel/server.py

then start the frontend (``cd frontend && npm run dev:chat``) and chat at http://localhost:5173.
Needs ``OPENAI_API_KEY`` (or ``PYDANTIC_AI_MODEL=anthropic:...`` + ``ANTHROPIC_API_KEY``).

Or just run ``mise r examples:pydantic-travel`` to start both at once.
"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import rb2

# Runnable as a script: examples/pydantic_travel/ is sys.path[0], so `agent` imports as a sibling.
from agent import FlightSearchDeps, flight_agent
from pydantic_ai import AgentRunResultEvent
from pydantic_ai.messages import AgentStreamEvent, ModelMessage
from rb2.adapters.pydantic import build_tools
from rb2.auth.config import google_client_id, google_client_secret
from rb2.connections.config import google_client_id, google_client_secret

# GoogleCalendarTools is shared verbatim across the travel examples — add examples/_shared to the path.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "_shared"))

from calendar_tools import GoogleCalendarTools  # noqa: E402  # ty: ignore[unresolved-import]

app = rb2.create_app()

# An optional capability the user opts into from the widget: connecting it grants the extra Google
# Calendar scope on the same account (incremental authorization) and unlocks GoogleCalendarTools for
# this user's turns. Until then the agent simply has no calendar tools. OAuth2Resolver is the
# reusable, provider-agnostic piece — a future Slack (or any other OAuth2 provider) connection would
# be a second OAuth2ProviderConfig plus a second OAuth2Resolver(...), no other framework code changes.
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


@app.agent(name="flight_search")
async def flight_search(
    user_input: str,
    agui_history: list[Any],
    agent_history: list[ModelMessage],
    user_context: rb2.UserContext,
    settings: dict,
) -> AsyncIterator[AgentStreamEvent | AgentRunResultEvent]:
    """One turn of the flight-search agent, as a native Pydantic AI event stream.

    Calendar tools are attached per turn, only when the current user has connected Google Calendar —
    the framework did the grant lookup + token refresh before this function ran, and
    ``build_tools()`` renders this turn's capability set as ready-to-use toolsets.
    """
    deps = FlightSearchDeps()  # per-turn plan scratchpad; the plan itself streams as tool calls
    toolsets = build_tools()
    async with flight_agent.run_stream_events(
        user_input, deps=deps, message_history=agent_history, toolsets=toolsets or None
    ) as events:
        async for event in events:
            yield event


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
