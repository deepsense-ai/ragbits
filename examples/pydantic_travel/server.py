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
from rb2.auth import (
    AuthConfig,
    GoogleOAuth2Provider,
    OAuth2SignInProvider,
    OidcSignInProvider,
    PasswordSignInProvider,
    SignInProvider,
    auth,
)
from rb2.auth.config import (
    declared_roles,
    ggg_token,
    ggg_url,
    oidc_client_id,
    oidc_client_secret,
    oidc_display_name,
    oidc_issuer,
    oidc_name,
    oidc_scopes,
    oidc_sign_out_return_param,
    oidc_sign_out_url,
)
from rb2.connections.config import google_client_id, google_client_secret
from rb2.skills import skills

# GoogleCalendarTools is shared verbatim across the travel examples — add examples/_shared to the path.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "_shared"))

from calendar_tools import GoogleCalendarTools  # noqa: E402  # ty: ignore[unresolved-import]

app = rb2.create_app()

# --- Signing in ---------------------------------------------------------------------------------
#
# Every way into this app, stated as a list. Delete a line and that way is gone — from the routes,
# from `/api/auth/providers`, from the sign-in screen and from the console's create-user form,
# because all four read this one registry (ADR 0049). Nothing else has to be touched.
#
# The alternative is to pass nothing (`app.use(auth())`) and let the environment decide
# (GOOGLE_CLIENT_ID / OIDC_ISSUER / LOCAL_PASSWORD_AUTH); the two are mutually exclusive, because
# which one wins would otherwise be guesswork.

#: Where this app is actually reached — the launcher sets BASE_URL to the URL it publishes this
#: agent at, and every OAuth2 redirect_uri below is built from it. Read at import, not hard-coded:
#: a callback URL that disagrees with the browser's address is the whole of `redirect_uri_mismatch`.
BASE = rb2.config.base_url().rstrip("/")

#: The stand-in company IdP: `examples/_shared/dev_oidc_issuer.py`, started by `mise run server`.
#: Fixed rather than configurable — it is this repo's test fixture, and a login that needs no cloud
#: account is the point of it. A *real* issuer goes in the OIDC_* slot below, beside it rather than
#: instead of it, so both can be exercised in one run.
CORP_ISSUER = "http://localhost:9000"


def sign_in_providers() -> list[SignInProvider]:
    """The providers this deployment offers, in the order the sign-in screen renders them."""
    providers: list[SignInProvider] = []

    # 1. Google. Skipped rather than half-configured when there is no client: a button that leads
    #    to an error page is worse than no button.
    if google_client_id() and google_client_secret():
        providers.append(
            OAuth2SignInProvider(
                AuthConfig(
                    provider=GoogleOAuth2Provider,
                    client_id=google_client_id(),
                    client_secret=google_client_secret(),
                    redirect_uri=f"{BASE}/api/auth/callback/google",
                    ggg_url=ggg_url(),
                    ggg_token=ggg_token(),
                    roles=declared_roles(),
                )
            )
        )

    # 2. Company SSO — the dev issuer, so there is always one OIDC login to drive with no account
    #    anywhere. Endpoints come from its discovery document like any other (ADR 0050).
    providers.append(
        OidcSignInProvider(
            name="corp",
            display_name="Company SSO",
            issuer=CORP_ISSUER,
            client_id="demo-client",
            client_secret="demo-secret",
            redirect_uri=f"{BASE}/api/auth/callback/corp",
        )
    )

    # 3. A real OpenID Connect issuer — an AWS Cognito user pool, an Okta org, a Keycloak realm.
    #    Skipped rather than half-configured, for the reason Google is. Everything that differs
    #    between issuers is discovered or configured, not coded: the endpoints, whether the token
    #    endpoint wants HTTP Basic, and where to end the session upstream (ADR 0050, ADR 0051).
    #
    #    `OIDC_NAME` is the `{provider}` segment of the route and the redirect_uri, so it must match
    #    the callback URL registered at the issuer — with OIDC_NAME=cognito that is
    #    `{BASE}/api/auth/callback/cognito`.
    if oidc_issuer() and oidc_client_id() and oidc_client_secret():
        providers.append(
            OidcSignInProvider(
                name=oidc_name(),
                display_name=oidc_display_name() or "Cognito",
                issuer=oidc_issuer() or "",
                client_id=oidc_client_id() or "",
                client_secret=oidc_client_secret() or "",
                redirect_uri=f"{BASE}/api/auth/callback/{oidc_name()}",
                scopes=oidc_scopes(),
                sign_out_url=oidc_sign_out_url(),
                sign_out_return_param=oidc_sign_out_return_param(),  # type: ignore[arg-type]
            )
        )

    # 4. Local username/password, for whoever the IdPs do not cover. Accounts are provisioned from
    #    the console — never self-registration (ADR 0047).
    providers.append(PasswordSignInProvider())

    return providers


app.use(auth(sign_in_providers()))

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
