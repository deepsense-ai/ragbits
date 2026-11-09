"""Serve a Claude Agent SDK travel agent through the ragbits AG-UI server.

The Claude counterpart of ``examples/{pydantic,openai}_travel``. Claude's adapter is a *class* adapter
(``ClaudeAgentAdapter``) served via ``app.fastapi(adapters=...)``, not the ``@app.agent`` function
path the other two use — its session-resume orchestration (mirrored to the server's embedded database) lives inside the
adapter, not in an agent function.

Connections are declared and registered **identically** to the other two examples — the same
``conns.add`` + ``conns.tools(GoogleCalendarTools)`` lines, the same shared tool class. The
runtime resolves the user's Google Calendar grant into the turn's capability set, and the adapter
attaches those tools as an in-process MCP server — only for a user who has connected. That is the
write-once-runs-on-every-SDK property, now including Claude, whose only Python-tool mechanism is an
MCP server.

Run (workspace venv — no database service needed; storage is an embedded file created on first run.
The ``claude`` CLI must be installed + authenticated, since the Claude Agent SDK drives it):

    uv run examples/claude_travel/server.py

then start the frontend (``cd channels/web && npm run dev:chat``) and chat at http://localhost:5173.
The model defaults to ``claude-haiku-4-5`` (override with ``CLAUDE_AGENT_MODEL``).

Or just run ``mise r examples:claude-travel`` to start both at once.
"""

from __future__ import annotations

import sys
from pathlib import Path

import rb2
import rb2.permissions
import uvicorn
from rb2.adapters.claude import ClaudeAgentAdapter
from rb2.auth import auth
from rb2.auth.config import declared_roles
from rb2.connections import GOOGLE, OAuth2Resolver, connections
from rb2.connections.config import google_client_id, google_client_secret
from rb2.core.config import serve_host, serve_port
from rb2.demo import claude_agent_model
from rb2.skills import skills
from rb2.web import WebChannel

# GoogleCalendarTools is shared verbatim across the travel examples — add examples/_shared to the path.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "_shared"))

from calendar_tools import GoogleCalendarTools  # noqa: E402  # ty: ignore[unresolved-import]
from drive_tools import GoogleDriveTools  # noqa: E402  # ty: ignore[unresolved-import]
from gmail_tools import GmailTools  # noqa: E402  # ty: ignore[unresolved-import]
from sign_in import sign_in_providers  # noqa: E402  # ty: ignore[unresolved-import]

SYSTEM_PROMPT = """\
You are a flight-search and trip-planning assistant. Help the user find flights and plan their trip,
laying out concrete steps and finishing with a concise recommendation.

Some tools appear only once the user has connected the matching account, so use whatever you are
given and never promise what you do not have:

- Google Calendar — add, list and cancel trip events. Only when the user asks to put something on
  their calendar, and confirm the date and time first if they are unclear.
- Gmail — search for booking confirmations, read one, and save a trip email as a draft. You never
  send mail; say that you have saved a draft for them to review.
- Google Drive — save an itinerary or packing list as a document, list what you saved before, read
  one back, revise it, or hand it over as a download. Read a document into context only when you
  have to reason over it; when the user just wants the file, deliver it instead.
"""

app = rb2.create_app()

# Identical to the Pydantic and OpenAI examples: three optional capabilities the user opts into
# from the widget, one Connect button each. Connecting one grants that connection's Google scopes
# — those and no others — and unlocks its tool class for this user's turns; until then the agent
# simply has no calendar, mail or document tools. All three run on the
# *same* Google OAuth2 client and share the one callback route (/api/connections/callback), so a
# further Google connection needs no second client and no second redirect URI registered.
# They stay three connections rather than one carrying every scope because a grant is stored
# per (user, connection_id): opting into the calendar without handing over the mailbox is a
# state a user can actually be in.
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
        restricted=True,
        display_name="Google Calendar",
        description="Let the assistant add and cancel calendar events for your trips.",
        resolver=OAuth2Resolver(
            provider=GOOGLE,
            scopes=["https://www.googleapis.com/auth/calendar.events"],
            scope_kind="user",
        ),
    )
    conns.tools("google-calendar")(GoogleCalendarTools)
    conns.add(
        "google-gmail",
        restricted=True,
        display_name="Gmail",
        description="Let the assistant find your booking confirmations and draft trip emails for you.",
        resolver=OAuth2Resolver(
            provider=GOOGLE,
            # `gmail.readonly` reads the mailbox; `gmail.compose` writes drafts (it also permits
            # sending, which GmailTools deliberately never does — see its module docstring). Both
            # are *restricted* scopes at Google: fine for the project's own test users, but a
            # production deployment needs app verification before outside users can consent.
            scopes=[
                "https://www.googleapis.com/auth/gmail.readonly",
                "https://www.googleapis.com/auth/gmail.compose",
            ],
            scope_kind="user",
        ),
    )
    conns.tools("google-gmail")(GmailTools)
    conns.add(
        "google-drive",
        restricted=True,
        display_name="Google Drive",
        description="Let the assistant save your itineraries and trip notes as documents in Drive.",
        resolver=OAuth2Resolver(
            provider=GOOGLE,
            # `drive.file` grants access only to files this app itself created — not the user's
            # existing Drive. That is the whole capability GoogleDriveTools needs, and unlike the
            # Gmail scopes above it is *non-sensitive*: no app verification, so this connection
            # works for outside users on an unverified deployment. Reading the user's own documents
            # would mean `drive.readonly`, a restricted scope and a far larger ask.
            scopes=["https://www.googleapis.com/auth/drive.file"],
            scope_kind="user",
        ),
    )
    conns.tools("google-drive")(GoogleDriveTools)
    app.configure([conns])
else:
    conns = None
    print(
        "NOTE: GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET are not set — the Google Calendar, Gmail and\n"
        "      Drive connections are disabled and the agent runs without their tools. Set them in\n"
        "      .env to enable them.",
        flush=True,
    )

# --- Signing in ---------------------------------------------------------------------------------
#
# The same four ways in the Pydantic example offers, from the one list they share
# (`../_shared/sign_in.py`): Google when a client is configured, the dev issuer's Company SSO,
# a real OIDC issuer when OIDC_* is set, and local username/password. Each provider's redirect_uri
# is built from BASE_URL there, so this example's callback URLs match the other two exactly.
#
# Sign-in: who the caller is. What they may *reach* is the scope catalog registered below — two
# questions, two extensions, and this one no longer carries a vocabulary for the other (ADR 0143).
app.configure([auth(sign_in_providers(declared_roles()))])

# The house procedures this agent follows, kept as files rather than pasted into SYSTEM_PROMPT.
# Shared with the other travel examples the same way the connected tool classes above are: one
# procedure, one file, read by whichever SDK is serving it. Only the names and descriptions reach
# the prompt; the model calls `skills__read_skill` for a body on the turns where it decided the
# procedure applies, so the prompt does not grow by a procedure per skill (ADR 0075). Adding a skill
# is a new directory and no code.
procedures = skills(Path(__file__).resolve().parent.parent / "_shared" / "skills")
app.configure([procedures])

# What an operator may grant, and therefore what a role can be built out of: every gated connection
# and every restricted procedure, each naming the scope it derives from its own id (ADR 0143).
# Assembled here, from the catalogs that already name them, so adding a gated connection does not
# also mean typing its name into a second place — and so a role builder cannot offer a tick no gate
# reads. Composed by the app rather than discovered: an extension reaching into another's catalog
# would be a dependency the packaging refuses, and two method calls are the smaller thing.
app.configure([rb2.permissions.permissions(scopes=[*(conns.scopes() if conns else []), *procedures.scopes()])])

# The class adapter carries the model + prompt; the connection tools reach it through the turn's
# capability set (the runtime resolves them, the adapter attaches them as an in-process MCP server).
adapter = ClaudeAgentAdapter(model=claude_agent_model(), system_prompt=SYSTEM_PROMPT)

app.add_channel(
    WebChannel()
    .set_welcome(
        title="Where are we flying?",
        message="I search flights, compare fares, and plan the trip step by step.",
    )
    .set_conversation_starters(
        [
            "Find me a flight from Warsaw to Tokyo next month",
            "What's the cheapest way to get to Lisbon this weekend?",
            "Plan a two-city Europe trip under $800",
        ]
    )
    .set_themes(["deepsense", "deepsense-dark", "default"], default="deepsense")
)


if __name__ == "__main__":
    uvicorn.run(app.fastapi(adapters={"claude_agent": adapter}), host=serve_host(), port=serve_port())
