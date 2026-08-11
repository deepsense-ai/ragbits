"""Serve a Claude Agent SDK travel agent through the ragbits AG-UI server.

The Claude counterpart of ``examples/{pydantic,openai}_travel``. Claude's adapter is a *class* adapter
(``ClaudeAgentAdapter``) served via ``app.fastapi(adapters=...)``, not the ``@app.agent`` function
path the other two use — its session-resume orchestration (mirrored to the server's embedded database) lives inside the
adapter, not in an agent function.

Connections are declared and registered **identically** to the other two examples — the same
``conns.add`` + ``conns.tools(GoogleCalendarTools)`` lines, the same shared tool class. The
catalog is handed to the adapter explicitly (``connections=conns``), so the adapter resolves the
user's Google Calendar grant and attaches the calendar tools per turn as an in-process
MCP server — only for a user who has connected. That is the write-once-runs-on-every-SDK property,
now including Claude, whose only Python-tool mechanism is an MCP server.

Run (workspace venv — no database service needed; storage is an embedded file created on first run.
The ``claude`` CLI must be installed + authenticated, since the Claude Agent SDK drives it):

    uv run examples/claude_travel/server.py

then start the frontend (``cd frontend && npm run dev:chat``) and chat at http://localhost:5173.
The model defaults to ``claude-haiku-4-5`` (override with ``CLAUDE_AGENT_MODEL``).

Or just run ``mise r examples:claude-travel`` to start both at once.
"""

from __future__ import annotations

import sys
from pathlib import Path

import rb2
import uvicorn
from rb2.history.config import claude_agent_model
from rb2.serve.config import serve_host, serve_port
from rb2.connections import GOOGLE, OAuth2Resolver, connections
from rb2.auth.config import google_client_id, google_client_secret
from rb2.demo import claude_agent_model

# GoogleCalendarTools is shared verbatim across the travel examples — add examples/_shared to the path.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "_shared"))

from calendar_tools import GoogleCalendarTools  # noqa: E402  # ty: ignore[unresolved-import]

SYSTEM_PROMPT = """\
You are a flight-search and trip-planning assistant. Help the user find flights and plan their trip,
laying out concrete steps and finishing with a concise recommendation.

When the user has connected Google Calendar, you can add, list, and cancel trip events on their
calendar with the calendar tools. Only use them when the user asks to put something on their
calendar, and confirm the date and time first if they are unclear.
"""

app = rb2.create_app()

# Identical to the Pydantic and OpenAI examples: one optional capability the user opts into from the
# widget. Connecting it grants the Google Calendar scope (incremental authorization) and unlocks
# GoogleCalendarTools for this user's turns; until then the agent simply has no calendar tools.
# Google is optional here, and "optional" has to mean the server still starts without it: the
# framework validates every declared connection at boot, so declaring a Google connection with no
# GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET fails the build outright. Check once, up front, and simply
# do not declare the capability when its provider is unconfigured — `conns` then stays None and
# `build_connection_tools` answers with no tools.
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

# The class adapter carries the model + prompt, and takes the connection catalog explicitly —
# it resolves + attaches the connection tools per turn as an in-process MCP server.
adapter = ClaudeAgentAdapter(model=claude_agent_model(), system_prompt=SYSTEM_PROMPT, connections=conns)

app.set_welcome(
    title="Where are we flying?",
    message="I search flights, compare fares, and plan the trip step by step.",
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
    uvicorn.run(app.fastapi(adapters={"claude_agent": adapter}), host=serve_host(), port=serve_port())
