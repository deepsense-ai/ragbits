"""Serve the trip concierge from ``agent.py`` — the master example: every framework feature on one agent.

One Pydantic AI agent, every seam the framework offers. The guided tour, top to bottom:

1.  **App + agent function** — ``rb2.create_app()`` builds the application; ``@app.agent``
    registers a plain async-generator function that yields the *native* Pydantic AI event stream
    (``Agent.run_stream_events``). The ``rb2-adapters-pydantic`` package translates it to
    AG-UI events over SSE and captures memory + usage for persistence.
2.  **Connections** (ADR 0006) — the ``rb2.connections`` catalog declares an
    opt-in Google Calendar capability (``conns.add`` + ``OAuth2Resolver``); ``conns.tools`` registers
    the shared ``GoogleCalendarTools`` class and ``app.use(conns)`` wires the extension.
    ``build_tools()`` attaches the tools per turn, only for
    users who connected — the framework does the grant lookup + token refresh.
3.  **Multi-run turn + subagent card** (ADR 0008, ADR 0009) — when a message opens a new
    trip, the function fans out one researcher per dimension, yields an ``AgentRunResultEvent``
    per sub-run (usage *accumulates* across runs), and streams a live subagent-progress card
    (``rb2.SubagentProgress``) inline with the native stream.
4.  **Artifacts, both directions** (ADR 0011) — ``app.set_uploads(True)`` enables the
    composer's file picker; uploads ride the trailing user message as multimodal parts, which
    ``_uploaded_files`` hands to the agent as ``BinaryContent``. The ``save_itinerary`` tool emits
    the finished itinerary via ``rb2.emit_artifact`` — streamed as a download card, stored in
    the tenant blob store.
5.  **Write-time annotations** (ADR 0010) — three closed-label dimensions:
    ``intent`` runs ``phase="before"`` so the agent function reads it off
    ``before_labels()`` to decide whether to fan out; ``topic`` and ``stage`` run after
    the turn, off the latency path.
6.  **Turn epilogue** (ADR 0018) — ``annotations_card`` renders this turn's labels, and the
    custom ``booking_nudge`` producer reacts to the ``stage`` dimension flipping to "deciding" by
    suggesting the itinerary file + calendar connection. ``classify_inline=True`` lets both see
    this turn's after-phase labels.
7.  **UI config** — welcome, starter chips, themes, the ``plan_tool`` frontend plugin (folds
    ``update_plan`` calls into a live plan card), and uploads — all served from ``GET /api/config``.
8.  **Console tools** (ADR 0169) — ``rb2.tool_console`` hands the concierge's own tools to the
    launcher console's **Tools** page, where an operator reads each contract and calls it.
9.  **Zero-code features** you get by serving at all: embedded-database-backed dual history + replay
    (ADR 0002), message feedback + bug reports (ADR 0016), Google SSO when
    ``GOOGLE_CLIENT_ID``/``GOOGLE_CLIENT_SECRET``/``BASE_URL`` are set, OpenTelemetry/Langfuse
    when ``rb2-otel`` is installed and ``OTEL_ENABLED`` is truthy (ADR 0012), reactive
    context-window compaction, and client-disconnect cancellation (ADR 0013).

Run (workspace venv — no database service needed; storage is an embedded file created on first
run. Build the chat UI once via ``cd channels/web && npm run build --workspace=apps/chat``):

    uv run examples/trip_concierge/server.py

then chat at http://127.0.0.1:8100 — one consolidated server: the web channel's ``set_frontend`` serves
the built UI same-origin with the API, so the sign-in session cookie is first-party for every fetch.
Needs ``OPENAI_API_KEY`` (or ``PYDANTIC_AI_MODEL=anthropic:...`` + ``ANTHROPIC_API_KEY``).

``GOOGLE_CLIENT_ID``/``GOOGLE_CLIENT_SECRET`` are optional: with them you get Google SSO and the
declared calendar connection; without them the server still starts — it prints a warning, skips the
calendar connection, and prints an **invitation link** (``/?invite=<token>``, a signed bearer token
the chat UI sends on every request) that anyone can open to use the app without signing in.

Or just run ``mise r examples:trip-concierge`` to build the UI and start the server in one go.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import os
import secrets
import sys
from collections.abc import AsyncIterator
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import rb2
from ag_ui.core import BaseEvent

# Runnable as a script: examples/trip_concierge/ is sys.path[0], so the sibling agent imports as-is.
from agent import (
    INTENT_LABELS,
    RESEARCH_DIMENSIONS,
    STAGE_LABELS,
    TOPIC_LABELS,
    TripDeps,
    classify_intent,
    classify_stage,
    classify_topics,
    concierge_agent,
    concierge_brief,
    research_dimension,
    save_itinerary,
    update_plan,
    web_search,
)
from pydantic_ai import AgentRunResultEvent
from pydantic_ai.messages import AgentStreamEvent, BinaryContent, ModelMessage
from rb2 import ConsoleTool, Epilogue, ToolSpec, annotations_card, text_message
from rb2.config import base_url
from rb2.auth.embed_tokens import mint_embed_token
from rb2.adapters.pydantic import build_tools
from rb2.annotations import Annotator, TurnText, single_label
from rb2.annotations.serve import annotations, before_labels
from rb2.auth import DeveloperSignInProvider, auth, installed_providers_from_env
from rb2.config import base_url, configured
from rb2.connections import connections
from rb2.connections import GOOGLE, OAuth2Resolver, connections
from rb2.connections.config import google_client_id, google_client_secret

# GoogleCalendarTools is shared verbatim across the travel examples — add examples/_shared to the path.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "_shared"))

from calendar_tools import GoogleCalendarTools  # noqa: E402  # ty: ignore[unresolved-import]

app = rb2.create_app()

# Behind the launcher (`mise run dev`) sign-in is the launcher's, and this directory's `ragbits.toml`
# offers a developer sign-in there (ADR 0167). Declaring `DeveloperSignInProvider` is the
# application's half: undeclared, the login hook refuses it. Without a launcher it offers no button,
# and it refuses every sign-in while BASE_URL is not local. The installed issuers (Google, when its
# variables are set) stay as installing rb2-auth alone would configure them.
#
# The developer page's roles are the application's; the hook automatically
# names the launcher console role (ADR 0188), so a developer described as `admin` administers
# the console too. Everyone else gets no opinion, and the role an operator set stands.
app.use(
    auth(
        providers=[*installed_providers_from_env(), DeveloperSignInProvider()],
        console_role=lambda user: "admin" if "admin" in user.metadata.get("roles", ()) else None,
    )
)

#: Set by the launcher on every process it supervises; there the developer sign-in is the way in.
UNDER_LAUNCHER = os.environ.get("RAGBITS_LAUNCHER") == "1"

# Every Google-backed piece (SSO sign-in, the calendar connection) needs GOOGLE_CLIENT_ID/
# GOOGLE_CLIENT_SECRET. Declaring the connection without them would fail the framework's boot-time
# connection validation, so the example checks once up front and degrades instead of dying: no
# credentials means no calendar capability and no cookie sign-in — the server warns and hands out
# an invitation link (see `_print_invitation_link`) so the app stays usable.
GOOGLE_CONFIGURED = bool(google_client_id() and google_client_secret())

if GOOGLE_CONFIGURED:
    # An optional capability the user opts into from the widget: connecting it grants the Google
    # Calendar scope — that one and no other — and unlocks GoogleCalendarTools for this user's
    # turns. Until then the agent simply has no calendar tools.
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
    if not UNDER_LAUNCHER:
        print(
            "WARNING: GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET are not set — starting without Google.\n"
            "         Google SSO sign-in and the Google Calendar connection are disabled; use the\n"
            "         invitation link printed below to open the app. Set the credentials in .env to\n"
            "         enable sign-in and the calendar capability.",
            file=sys.stderr,
        )


def _uploaded_files(agui_history: list[Any]) -> list[BinaryContent]:
    """Uploaded files, as Pydantic AI ``BinaryContent`` the agent can read.

    Uploads ride the trailing user message as AG-UI multimodal parts with inline ``data`` sources
    (ADR 0011); only the trailing position carries new input (ADR 0005). The serving layer
    dehydrates the event-log copy to blob refs, but hands the live run the inline bytes.
    """
    message = agui_history[-1] if agui_history else None
    if getattr(message, "role", None) != "user":
        return []
    content = getattr(message, "content", None)
    if not isinstance(content, list):
        return []
    files: list[BinaryContent] = []
    for part in content:
        source = getattr(part, "source", None)
        if getattr(source, "type", None) != "data":
            continue
        value = source.value
        if value.startswith("data:") and ";base64," in value:
            value = value.split(";base64,", 1)[1]
        try:
            data = base64.b64decode(value)
        except (binascii.Error, ValueError):
            continue
        mime = getattr(source, "mime_type", None) or "application/octet-stream"
        files.append(BinaryContent(data=data, media_type=mime))
    return files


@app.agent(name="trip_concierge")
async def trip_concierge(
    user_input: str,
    agui_history: list[Any],
    agent_history: list[ModelMessage],
    user_context: rb2.UserContext,
    settings: dict,
) -> AsyncIterator[AgentStreamEvent | AgentRunResultEvent | BaseEvent]:
    """One turn: fan out researchers when a new trip opens, then stream the concierge.

    The before-phase ``intent`` label (already classified — ``before_labels()``) decides
    the shape of the turn: ``plan_trip`` triggers the parallel research fan-out, everything else
    goes straight to the concierge. Uploaded files and connected calendar tools are attached
    per turn either way.
    """
    # A missing label (classifier failure is best-effort by design) falls back on the obvious
    # default: a first message plans a trip, a follow-up refines one.
    default_intent = "plan_trip" if not agent_history else "refine_trip"
    intent = (before_labels().get("intent") or [default_intent])[0]

    files = _uploaded_files(agui_history)
    toolsets = build_tools()
    deps = TripDeps()  # per-turn plan scratchpad; the plan itself streams as tool calls

    prompt = user_input
    if intent == "plan_trip" and user_input:
        # Fan out the researchers, one per dimension, and keep the wait visible: a live subagent
        # card (ADR 0009) plus an AgentRunResultEvent per sub-run so usage accumulates
        # (ADR 0008). Results are consumed as they complete — no researcher waits on another.
        progress = rb2.SubagentProgress()
        for dimension, label in RESEARCH_DIMENSIONS.items():
            progress.add(dimension, label, status="in_progress", summary="searching…")
        yield progress.snapshot()

        findings = {}
        tasks = [asyncio.ensure_future(research_dimension(d, user_input)) for d in RESEARCH_DIMENSIONS]
        for coro in asyncio.as_completed(tasks):
            dimension, result = await coro
            if result is None:
                yield progress.mark(dimension, "failed", summary="no results")
                continue
            yield AgentRunResultEvent(result=result)
            findings[dimension] = result.output
            yield progress.mark(
                dimension,
                "completed",
                summary=result.output.headline,
                detail={"highlights": result.output.highlights, "sources": result.output.sources},
            )
        if findings:
            prompt = concierge_brief(user_input, findings)

    # The concierge runs last, streamed — and because it is the final run finalized, its history is
    # the memory this conversation continues from (ADR 0008).
    concierge_input = [prompt, *files] if files else prompt
    async with concierge_agent.run_stream_events(
        concierge_input, deps=deps, message_history=agent_history, toolsets=toolsets or None
    ) as events:
        async for event in events:
            yield event


# --- Write-time annotations: three closed-label dimensions across both phases (ADR 0010) -----


async def _classify_intent(turn: TurnText) -> str:
    # Per-message: labels only what the user just said, so the agent function can act on it.
    return await classify_intent(turn.user_text or "")


async def _classify_topics(turn: TurnText) -> list[str]:
    return await classify_topics(turn.conversation or turn.user_text or "")


async def _classify_stage(turn: TurnText) -> str:
    return await classify_stage(turn.conversation or turn.user_text or "")


app.use(
    annotations(
        # before: classified pre-response, handed to the agent via before_labels().
        intent=Annotator(
            labels=INTENT_LABELS, classify=_classify_intent, render=single_label, phase="before", version="v1"
        ),
        # after: classified post-commit, off the latency path (they can see the reply).
        topic=Annotator(labels=TOPIC_LABELS, classify=_classify_topics, version="v1"),
        stage=Annotator(labels=STAGE_LABELS, classify=_classify_stage, render=single_label, version="v1"),
    )
)


async def booking_nudge(epilogue: Epilogue) -> list[BaseEvent]:
    """Nudge once, the turn the planning flips to "deciding": tie the stage label back to features.

    An epilogue producer runs post-commit, best-effort, inside the epilogue budget (ADR 0018);
    firing only on the transition keeps it from nagging every turn.
    """
    current = (epilogue.annotations.get("stage") or [None])[0]
    prior = ((epilogue.previous_annotations or {}).get("stage") or [None])[0]
    if current == "deciding" and prior != "deciding":
        return text_message(
            "Sounds like this trip is coming together — ask me to *save the itinerary as a file* "
            "and it arrives as a download, and if you connect Google Calendar I can put the dates "
            "straight on your calendar."
        )
    return []


# classify_inline=True: after-phase classification runs inside the epilogue, so both producers see
# THIS turn's labels (annotations_card renders them; booking_nudge reacts to them).
app.set_epilogue(annotations_card, booking_nudge, classify_inline=True)


# --- Console tools: the concierge's own tools on the console's Tools page (ADR 0169) ------------

# `update_plan` reads its plan off the run's deps; a console call gets a fresh scratchpad.
_DECLARATIONS = {
    "web_search": rb2.declare_tool(web_search, name="web_search"),
    "update_plan": rb2.declare_tool(update_plan, name="update_plan", hidden_parameters={"ctx"}),
    "save_itinerary": rb2.declare_tool(save_itinerary, name="save_itinerary"),
}
_TITLES = {"web_search": "Search the web", "update_plan": "Update the plan", "save_itinerary": "Save the itinerary"}


class ConciergeTools:
    """The concierge agent's tools, listed and called from the launcher console.

    The Google Calendar tools are left out: they act with one user's connected credential, and the
    console's operator is not a user of this app with a grant to act on.
    """

    async def tools(self) -> list[ConsoleTool]:
        return [
            ConsoleTool(declaration, title=_TITLES[name], group="Concierge")
            for name, declaration in _DECLARATIONS.items()
        ]

    async def bind(self, name: str, operator: str | None) -> ToolSpec | None:
        declaration = _DECLARATIONS.get(name)
        if declaration is None:
            return None
        if name == "update_plan":
            return declaration.bind(partial(update_plan, SimpleNamespace(deps=TripDeps())))
        # Outside a served turn `save_itinerary` delivers nothing: emit_artifact warns and ignores it.
        return declaration.bind(web_search if name == "web_search" else save_itinerary)


app.use(rb2.tool_console(ConciergeTools()))


# --- UI config: the web channel's, served from GET /api/config (ADR 0168) -------------------------

# Serve the built chat UI same-origin with the API: one host means the OAuth2 session cookie set
# by the sign-in callback is first-party for every fetch — no cross-origin cookie caveats.
#
# The checkout's own build when there is one; otherwise the dist the launcher or the agent image hands
# down as `RAGBITS_FRONTEND_DIST` — read here, because the web channel reads nothing from the
# environment itself (ADR 0168). `set_frontend` is an assertion about where the UI is, so a wrong
# path is a hard boot error by design: an unconditional checkout path would be a server that cannot
# start until someone has run npm, and one that cannot start at all where the checkout does not
# exist (an agent image, where the dist is `/app/ui`). With neither, `None` is headless — the API
# still serves, there is simply no page at `/`. The console link is the launcher's to hand down too.
CHAT_DIST = Path(__file__).resolve().parents[2] / "channels" / "web" / "apps" / "chat" / "dist"
app.add_channel(
    WebChannel()
    .set_welcome(
        title="Where to?",
        message=(
            "Name a trip and three researchers fan out on flights, stays, and things to do — then we "
            "refine it together. Attach notes, export the itinerary, connect your calendar."
        ),
    )
    .set_conversation_starters(
        [
            "Plan 10 days in Japan in October for two, mid-range budget",
            "Long weekend in Lisbon — where should we stay and what's unmissable?",
            "I have $1500 and a week off in March. Surprise me.",
        ]
    )
    .set_themes(["deepsense", "deepsense-dark", "default"], default="deepsense")
    .set_frontend(CHAT_DIST if (CHAT_DIST / "index.html").is_file() else os.environ.get("RAGBITS_FRONTEND_DIST"))
)
# The application's, not the web channel's: the request gate judges every turn against it, and the
# web channel publishes it as the composer's file picker. Uploads ride the trailing user message.
app.set_uploads(True)


# --- invitation link: the no-Google way in ------------------------------------------------------

INVITE_TTL_SECONDS = 7 * 24 * 3600  # a week — long enough to share around, not a standing credential


def _print_invitation_link() -> None:
    """Mint and print a link that lets anyone use the app without Google sign-in.

    The link carries a signed embed token (the same bearer mechanism the embedded widget uses) as
    ``/?invite=<token>``; the chat UI picks it up from the query string and sends it as
    ``Authorization: Bearer`` on every request, so no cookie session — and no Google — is needed.
    Everyone who opens the link shares one guest identity, which is exactly right for trying the
    example out. When ``EMBED_SIGNING_SECRET`` isn't set, a per-process secret is generated, so
    links stop working on restart; set the env var to keep them valid across restarts.
    """
    if embed_signing_secret() is None:
        os.environ["EMBED_SIGNING_SECRET"] = secrets.token_urlsafe(32)
        print(
            "NOTE: EMBED_SIGNING_SECRET is not set — generated a per-run secret, so this "
            "invitation link expires when the server restarts.",
            file=sys.stderr,
        )
    token = mint_embed_token(
        user_id="invited-guest",
        tenant_key="trip-concierge",
        secret=embed_signing_secret() or "",
        ttl_seconds=INVITE_TTL_SECONDS,
    )
    print(f"\nInvitation link (valid 7 days):\n\n    {base_url()}/?invite={token}\n", file=sys.stderr)


if __name__ == "__main__":
    if not GOOGLE_CONFIGURED and not UNDER_LAUNCHER:
        _print_invitation_link()
    app.run()
