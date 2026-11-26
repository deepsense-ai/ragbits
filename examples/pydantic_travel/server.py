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

then start the frontend (``cd channels/web && npm run dev:chat``) and chat at http://localhost:5173.
Needs ``OPENAI_API_KEY`` (or ``PYDANTIC_AI_MODEL=anthropic:...`` + ``ANTHROPIC_API_KEY``).

Or just run ``mise r examples:pydantic-travel`` to start both at once.
"""

from __future__ import annotations

import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import rb2
import rb2.onboarding
import rb2.permissions
import rb2.settings

# Runnable as a script: examples/pydantic_travel/ is sys.path[0], so `agent` imports as a sibling.
from agent import FlightSearchDeps, flight_agent
from pydantic import BaseModel, Field
from pydantic_ai import AgentRunResultEvent
from pydantic_ai.messages import AgentStreamEvent, ModelMessage
from rb2.adapters.pydantic import build_context, build_tools
from rb2.auth import auth
from rb2.auth.config import declared_roles
from rb2.config import configured, load_env
from rb2.connections import GOOGLE, OAuth2Resolver, connections
from rb2.connections.config import google_client_id, google_client_secret
from rb2.skills import skills
from rb2.slack import declare_connection as declare_slack_link
from rb2.slack import slack
from rb2.web import WebChannel

# The connected tool classes are shared verbatim across the travel examples — add examples/_shared
# to the path. None of them imports an agent SDK; each is a plain httpx client the framework
# instantiates with a resolved credential.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "_shared"))

from calendar_tools import GoogleCalendarTools  # noqa: E402  # ty: ignore[unresolved-import]
from drive_tools import GoogleDriveTools  # noqa: E402  # ty: ignore[unresolved-import]
from gmail_tools import GmailTools  # noqa: E402  # ty: ignore[unresolved-import]
from sign_in import sign_in_providers  # noqa: E402  # ty: ignore[unresolved-import]

app = rb2.create_app()

# --- Signing in ---------------------------------------------------------------------------------
#
# Every way into this app — Google, the dev issuer's Company SSO, a real OIDC issuer, and local
# username/password — is stated as a list in `../_shared/sign_in.py`, shared verbatim with the
# OpenAI and Claude travel examples so all three offer the same ways in and build the same
# redirect_uri from BASE_URL. Read that file to see what adding or deleting a provider costs; the
# whole of using it is the one `app.configure([auth(...)])` line below.

# Three optional capabilities the user opts into from the widget, one Connect button each:
# connecting one grants that connection's Google scopes — those and no others — and unlocks that
# connection's tool class for this user's turns. Until then the agent simply has no
# calendar, mail or document tools. OAuth2Resolver is the reusable, provider-agnostic piece — a
# future Slack (or any other OAuth2 provider) connection would be a second OAuth2ProviderConfig plus
# another OAuth2Resolver(...), no other framework code changes.
#
# Note what stayed the same between the second connection and the third: nothing outside this block
# and the tool class itself. That is the property the connections seam exists to have.
#
# All three run on the *same* Google OAuth2 client: the built-in GOOGLE provider defaults its
# client_id/client_secret from GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET, and every connection shares
# the one callback route (/api/connections/callback), so a further Google connection needs no second
# client and no second redirect URI registered at Google.
#
# They are nonetheless three *connections* rather than one carrying every scope, and that is the
# design rather than an accident. Grants are stored per (scope_key, connection_id), so opt-in stays
# per capability — calendar without mailbox access is a state a user can actually be in, and the
# three scope sets are not even in the same risk class (Drive's is non-sensitive; Gmail's two are
# restricted), so one blanket consent would price the cheapest capability at the dearest one's. And
# OAuth2Resolver.resolve re-checks the declared scopes against the stored grant on every turn:
# widening google-calendar's scope list would make every existing calendar grant scope-short, which
# reads as Disconnected in the panel until each user re-consents.
#
# Google is optional here, and "optional" has to mean the server still starts without it: the
# framework validates every declared connection at boot, so declaring a Google connection with no
# GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET fails the build outright. Check once, up front, and simply
# do not declare the capabilities when their provider is unconfigured — nothing is registered, and
# the turn's capability set simply carries no Google tools.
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

# --- Slack -------------------------------------------------------------------------------------
#
# The Slack channel (rb2-slack, docs/how-to/channels/answer_in_slack.md): one Slack app answers for
# this project — a DM to the bot, or an @mention in a channel, is a turn of this agent, and each
# Slack thread is one conversation, the same one the web UI lists. Like every channel it is off until
# the main file adds it (ADR 0168), and the library reads none of its settings from the environment:
# this file does, and passes them on. Off unless one of the three is set; a partial set fails the
# boot naming what is missing, rather than serving a webhook that can verify a request and not answer
# it.
#
# Beside it, the Slack *connection* — the "Slack" entry in the connections panel above. One consent
# links the person's Slack account, so the channel knows whom a message is from, and stores their
# Slack user token, which unlocks the read-only `slack__*` tools (search, channel history, threads,
# message links, people, text files) for this agent on every turn of that person, web or Slack
# (ADR 0177) — `build_tools()` below renders them with the rest. The Slack app lists the user scopes
# (docs/how-to/channels/slack-app-manifest.yaml). Restricted by default, so it gates on
# `connections:slack` (ADR 0143) — which reaches the role builder through `conns.scopes()` below —
# and the channel holds every message to the same scope: one administrator grant opens all three.
load_env()
# The role an enabled Slack channel starts with (ADR 0197): offered in the console and mapped to no
# scope — not even `ui:preview` below — so a channel reaches nothing gated until an operator says so.
SLACK_SERVICE_ACCOUNT_ROLE = "slack-location"
SLACK = {
    name: configured(os.environ.get(name))
    for name in ("SLACK_SIGNING_SECRET", "SLACK_BOT_TOKEN", "SLACK_TEAM_ID", "SLACK_CLIENT_ID", "SLACK_CLIENT_SECRET")
}
if SLACK["SLACK_SIGNING_SECRET"] or SLACK["SLACK_BOT_TOKEN"] or SLACK["SLACK_TEAM_ID"]:
    app.add_channel(
        slack(
            signing_secret=SLACK["SLACK_SIGNING_SECRET"] or "",
            bot_token=SLACK["SLACK_BOT_TOKEN"] or "",
            team_id=SLACK["SLACK_TEAM_ID"] or "",
            # Channels and group DMs run as their own account once enabled in the console, bound to
            # this tenant (ADR 0197); unset, only 1:1 DMs are answered.
            tenant=configured(os.environ.get("SLACK_TENANT")),
            service_account_role=SLACK_SERVICE_ACCOUNT_ROLE,
        )
    )
    if conns is None:
        conns = connections()
        app.configure([conns])
    declare_slack_link(
        conns, client_id=SLACK["SLACK_CLIENT_ID"] or "", client_secret=SLACK["SLACK_CLIENT_SECRET"] or ""
    )

# Sign-in: who the caller is. What they may *reach* is the scope catalog registered below — two
# questions, two extensions, and this one no longer carries a vocabulary for the other (ADR 0143).
app.configure([auth(sign_in_providers(declared_roles()))])


# The house procedures this agent follows, kept as files rather than pasted into `agent.py`'s
# SYSTEM_PROMPT. Shared with the other travel examples the same way the connected tool classes above
# are: one procedure, one file, read by whichever SDK is serving it. Only the names and descriptions
# reach the prompt; the model calls `skills__read_skill` for a body on the turns where it decided the
# procedure applies, so the prompt does not grow by a procedure per skill (ADR 0075). Adding a skill
# is a new directory and no code.
procedures = skills(Path(__file__).resolve().parent.parent / "_shared" / "skills")
app.configure([procedures])


class Preferences(BaseModel):
    """The user's own settings — the form behind the widget's *Settings* workspace entry, stored per
    user and handed to every turn as ``settings`` (the agent function's last argument)."""

    tone: str = Field("concise", json_schema_extra={"enum": ["concise", "detailed"]})
    home_airport: str = Field("", description="IATA code the searches start from, e.g. WAW")
    cite_sources: bool = True


app.configure([rb2.settings.settings(form=Preferences.model_json_schema())])

# What an operator may grant, and therefore what a role can be built out of: every gated connection
# and every restricted procedure, each naming the scope it derives from its own id (ADR 0143).
# Assembled here, from the catalogs that already name them, so adding a gated connection does not
# also mean typing its name into a second place — and so a role builder cannot offer a tick no gate
# reads. Composed by the app rather than discovered: an extension reaching into another's catalog
# would be a dependency the packaging refuses, and two method calls are the smaller thing.
#
# What the widget shows only to some people. `ui:preview` gates the prototype controls (ADR 0142):
# conferred by every declared role by default, and revocable per user from the console's
# permissions page — a deny there hides them for that person alone.
app.configure(
    [
        rb2.permissions.permissions(
            scopes=[
                *(conns.scopes() if conns else []),
                *procedures.scopes(),
                ("ui:preview", "See the widget's preview controls (usage, export, scheduled tasks, model choice)"),
            ],
            roles={role: ["ui:preview"] for role in declared_roles()},
            role_names=[*declared_roles(), SLACK_SERVICE_ACCOUNT_ROLE],
        )
    ]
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

    Connection tools are attached per turn, and only the ones the current user has actually
    connected — the framework did the grant lookup + token refresh for each before this function
    ran, and ``build_tools()`` renders this turn's capability set as ready-to-use toolsets. A user
    with Google Calendar connected and Gmail not gets the calendar tools and nothing else; this
    function does not know or care which, and gained no line when the second and third connections
    were added.
    """
    deps = FlightSearchDeps()  # per-turn plan scratchpad; the plan itself streams as tool calls
    toolsets = build_tools()
    # An agent function owns its own prompt, so it splices in what the turn's capability set wants
    # said — here the skills menu (a name and a description per skill). Pydantic AI appends run-level
    # `instructions` to the agent's own, so `agent.py` stays SDK-only and unaware of ragbits. Without
    # this line `skills__read_skill` is offered and the menu is not, and the model never calls it.
    async with flight_agent.run_stream_events(
        user_input,
        deps=deps,
        message_history=agent_history,
        toolsets=toolsets or None,
        instructions=build_context("system") or None,
    ) as events:
        async for event in events:
            yield event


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
app.set_uploads(True)  # the composer's Attach — uploads ride the trailing user message (ADR 0011)
# First-run guidance (ADR 0149): the tour for a newcomer, and *What's new* — the newest note in this
# directory, one Markdown file per release — for a reader coming back after a release.
app.configure([rb2.onboarding.onboarding(tour=True, release_notes=Path(__file__).resolve().parent / "release_notes")])


if __name__ == "__main__":
    app.run()
