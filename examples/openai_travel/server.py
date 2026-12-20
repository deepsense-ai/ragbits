"""Serve the OpenAI flight-search agent from ``agent.py`` through the ragbits AG-UI server.

The factory builds a fresh agent with the caller's connection tools each turn.
The OpenAI adapter passes the new input and stored history to the SDK and records usage.

Run (workspace venv — no database service needed; storage is an embedded file created on first run):

    uv run examples/openai_travel/server.py

then start the frontend (``cd channels/web && npm run dev:chat``) and chat at http://localhost:5173.
Needs ``OPENAI_API_KEY``. The model defaults to ``gpt-4o-mini`` (override with ``OPENAI_AGENTS_MODEL``).

Or just run ``mise r examples:openai-travel`` to start both at once.
"""

from __future__ import annotations

import sys
from pathlib import Path

import rb2
import rb2.permissions

# Runnable as a script: examples/openai_travel/ is sys.path[0], so `agent` imports as a sibling.
from agent import build_travel_agent
from agents import Agent
from rb2.adapters.openai import build_tools
from rb2.auth import auth
from rb2.auth.config import declared_roles
from rb2.connections import GOOGLE, OAuth2Resolver, connections
from rb2.connections.config import google_client_id, google_client_secret
from rb2.web import WebChannel

# GoogleCalendarTools is shared verbatim across the travel examples — add examples/_shared to the path.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "_shared"))

from calendar_tools import GoogleCalendarTools  # noqa: E402  # ty: ignore[unresolved-import]
from drive_tools import GoogleDriveTools  # noqa: E402  # ty: ignore[unresolved-import]
from gmail_tools import GmailTools  # noqa: E402  # ty: ignore[unresolved-import]
from sign_in import sign_in_providers  # noqa: E402  # ty: ignore[unresolved-import]

app = rb2.create_app()

# Identical to the Pydantic example: three optional capabilities the user opts into from the
# widget, one Connect button each. Connecting one grants that connection's Google scopes — those
# and no others — and unlocks its tool class for this user's turns; until then the agent simply
# has no calendar, mail or document tools. All three run on the *same*
# Google OAuth2 client and share the one callback route (/api/connections/callback), so a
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
# questions, two extensions, and this one no longer carries a vocabulary for the other.
app.configure([auth(sign_in_providers(declared_roles()))])

# What an operator may grant, and therefore what a role can be built out of: every gated connection
# and every restricted procedure, each naming the scope it derives from its own id.
# Assembled here, from the catalogs that already name them, so adding a gated connection does not
# also mean typing its name into a second place — and so a role builder cannot offer a tick no gate
# reads. Composed by the app rather than discovered: an extension reaching into another's catalog
# would be a dependency the packaging refuses, and two method calls are the smaller thing.
app.configure([rb2.permissions.permissions(scopes=[*(conns.scopes() if conns else [])])])


def flight_search() -> Agent:
    """Build the agent with the connections available to this caller for this turn."""
    return build_travel_agent(extra_tools=build_tools())


app.add_agent(factory=flight_search, name="flight_search", framework="openai_agents")
app.add_channel(
    WebChannel()
    .set_welcome(
        title="Where are we flying?",
        message="I search flights, compare fares, and plan the trip step by step — watch the plan build as I work.",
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
    app.run()
