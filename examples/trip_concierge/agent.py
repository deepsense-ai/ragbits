"""The trip concierge — the master example: every framework feature on one Pydantic AI agent.

The first half is plain Pydantic AI, the second wires it into a ragbits application; ``server.py``
only puts that application on the web. One conversation plans a whole trip:

- ``concierge_agent`` — the conversation's main agent. Its tools:
  - ``update_plan`` (``@tool``, reads deps) — the "plan before acting" scratchpad; the
    ``plan_tool`` frontend plugin folds its calls into a live plan card.
  - ``web_search`` (shared plain tool) — DuckDuckGo, no API key.
  - ``save_itinerary`` (``@tool_plain``) — delivers the finished itinerary as a downloadable
    markdown file via ``rb2.emit_artifact``.
- ``researcher_agent`` — a structured-output (``ResearchFindings``) subagent run once per
  research dimension (flights / stays / activities), fanned out in parallel when a trip opens.
- three tiny classifier agents (``intent`` / ``topic`` / ``stage``) — closed-label taxonomies
  wired up as write-time ``Annotator``s (before- and after-phase).

The application, top to bottom:

1.  **App + agent function** — ``rb2.create_app()`` builds the application; ``@app.agent``
    registers a plain async-generator function that yields the *native* Pydantic AI event stream
    (``Agent.run_stream_events``). The ``rb2-adapters-pydantic`` package translates it to
    AG-UI events over SSE and captures memory + usage for persistence.
2.  **Sign-in** (ADR 0167, ADR 0195) — ``auth(...)`` declares the developer sign-in the
    launcher offers next to the installed issuers, and names the console role a developer gets.
3.  **Connections** (ADR 0006) — the ``rb2.connections`` catalog declares an
    opt-in Google Calendar capability (``conns.add`` + ``OAuth2Resolver``); ``conns.tools`` registers
    the shared ``GoogleCalendarTools`` class and ``app.configure([conns])`` wires the extension.
    ``build_tools()`` attaches the tools per turn, only for
    users who connected — the framework does the grant lookup + token refresh.
4.  **Multi-run turn + subagent card** (ADR 0008, ADR 0009) — when a message opens a new
    trip, the function fans out one researcher per dimension, yields an ``AgentRunResultEvent``
    per sub-run (usage *accumulates* across runs), and streams a live subagent-progress card
    (``rb2.SubagentProgress``) inline with the native stream.
5.  **Artifacts, both directions** (ADR 0011) — ``app.set_uploads(True)`` enables the
    composer's file picker; uploads ride the trailing user message as multimodal parts, which
    ``_uploaded_files`` hands to the agent as ``BinaryContent``. The ``save_itinerary`` tool emits
    the finished itinerary via ``rb2.emit_artifact`` — streamed as a download card, stored in
    the tenant blob store.
6.  **Write-time annotations** (ADR 0010) — three closed-label dimensions:
    ``intent`` runs ``phase="before"`` so the agent function reads it off
    ``before_labels()`` to decide whether to fan out; ``topic`` and ``stage`` run after
    the turn, off the latency path.
7.  **Turn epilogue** (ADR 0018) — ``annotations_card`` renders this turn's labels, and the
    custom ``booking_nudge`` producer reacts to the ``stage`` dimension flipping to "deciding" by
    suggesting the itinerary file + calendar connection. ``classify_inline=True`` lets both see
    this turn's after-phase labels.
8.  **Console tools** (ADR 0169) — ``rb2.tool_console`` hands the concierge's own tools to the
    launcher console's **Tools** page, where an operator reads each contract and calls it.

Run without a server (workspace venv), as a terminal chatbot — the first message triggers the
research fan-out, follow-ups continue the conversation until "exit", "quit" or Ctrl-D. Outside a
served turn there is nowhere to deliver a file, so ``save_itinerary`` ships nothing:

    uv run examples/trip_concierge/agent.py "10 days in Japan in October, two of us, mid budget"
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import os
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, get_args

import rb2
from ag_ui.core import BaseEvent
from ddgs.ddgs import DDGS
from dotenv import load_dotenv
from pydantic import BaseModel
from pydantic_ai import Agent, AgentRunResultEvent, RunContext
from pydantic_ai.agent import AgentRunResult
from pydantic_ai.messages import AgentStreamEvent, BinaryContent, ModelMessage
from rb2 import ConsoleTool, Epilogue, ToolSpec, annotations_card, emit_artifact, text_message
from rb2.adapters.pydantic import build_tools
from rb2.annotations import Annotator, TurnText, single_label
from rb2.annotations.serve import annotations, before_labels
from rb2.auth import DeveloperSignInProvider, auth, installed_providers_from_env
from rb2.connections import GOOGLE, OAuth2Resolver, connections
from rb2.connections.config import google_client_id, google_client_secret

# GoogleCalendarTools is shared verbatim across the travel examples — add examples/_shared to the path.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "_shared"))

from calendar_tools import GoogleCalendarTools  # noqa: E402  # ty: ignore[unresolved-import]

load_dotenv()  # before constructing the Agents below, so a .env-only PYDANTIC_AI_MODEL is respected

MODEL = os.getenv("PYDANTIC_AI_MODEL", "openai:gpt-4o-mini")
MAX_SEARCH_RESULTS = 5


# --------------------------------------------------------------------------------------------------
# The concierge — the conversation's main agent
# --------------------------------------------------------------------------------------------------

SYSTEM_PROMPT = """\
You are a trip-planning concierge: flights, places to stay, things to do, budgets, and logistics.

Work method, every request:
1. Call `update_plan` first with a short list of concrete steps for how you will handle this \
request. Call it again whenever you finish or revise a step, passing the full updated plan.
2. When a research brief is included in the message, build on it instead of re-searching; use \
`web_search` to fill gaps or verify anything stale. Otherwise search yourself — several queries \
(different phrasing, specific airlines or districts, nearby airports) before answering.
3. Answer concretely: named options with approximate prices and the source URL for each. If the \
search results are inconclusive, say so plainly instead of inventing numbers.

When the user asks for the itinerary as a file (or to export/save it), render the full itinerary \
as clean markdown and call `save_itinerary` exactly once with a short kebab-case `.md` filename — \
do not paste the whole file into the chat as well.

If the user attached a document (notes, a booking confirmation, a packing list), read it and fold \
it into your planning. If calendar tools are available, use them only when the user asks to put \
something on their calendar.
"""


class PlanStep(BaseModel):
    description: str
    status: Literal["pending", "in_progress", "done"] = "pending"


@dataclass
class TripDeps:
    plan: list[PlanStep] = field(default_factory=list)


def _render_plan(steps: list[PlanStep]) -> str:
    marks = {"pending": " ", "in_progress": "~", "done": "x"}
    return "\n".join(f"  [{marks[s.status]}] {s.description}" for s in steps)


def web_search(query: str) -> list[dict]:
    """Search the web and return the top results (title, url, snippet) for the given query."""
    print(f"\n[web_search] {query!r}")
    results = DDGS().text(query, max_results=MAX_SEARCH_RESULTS)
    for r in results:
        print(f"  - {r['title']}: {r['href']}")
    return [{"title": r["title"], "url": r["href"], "snippet": r["body"]} for r in results]


concierge_agent = Agent(
    MODEL,
    deps_type=TripDeps,
    instructions=SYSTEM_PROMPT,
    tools=[web_search],
)


@concierge_agent.tool
def update_plan(ctx: RunContext[TripDeps], steps: list[PlanStep]) -> str:
    """Create or revise the working plan. Pass the full plan every time, not a diff."""
    ctx.deps.plan = steps
    print(f"\n[plan]\n{_render_plan(steps)}")
    return "Plan updated."


@concierge_agent.tool_plain
def save_itinerary(filename: str, markdown: str) -> str:
    """Deliver the finished itinerary as a downloadable markdown file. Call at most once per reply,
    and only when the user asked for the itinerary as a file."""
    emit_artifact(filename, markdown.encode("utf-8"), "text/markdown")
    return f"Delivered {filename} ({len(markdown)} characters)."


# --------------------------------------------------------------------------------------------------
# The researchers — one structured-output subagent run per dimension, fanned out in parallel
# --------------------------------------------------------------------------------------------------

RESEARCH_DIMENSIONS = {
    "flights": "Flights & getting there",
    "stays": "Where to stay",
    "activities": "Things to do",
}

RESEARCHER_INSTRUCTIONS = """\
You are a focused travel researcher. You are given one trip request and ONE dimension of it to
research (getting there, accommodation, or activities). Use `web_search` — several queries if
needed — and return only findings for your dimension: a one-line headline, 3-5 concrete
highlights (named options with approximate prices where you found them), and the source URLs you
actually used. If results are thin, say so in the headline rather than padding the highlights.
"""


class ResearchFindings(BaseModel):
    headline: str
    highlights: list[str]
    sources: list[str]


researcher_agent = Agent(
    MODEL,
    output_type=ResearchFindings,
    instructions=RESEARCHER_INSTRUCTIONS,
    tools=[web_search],
)


def researcher_prompt(dimension: str, request: str) -> str:
    return f"Trip request: {request}\n\nYour dimension: {RESEARCH_DIMENSIONS[dimension]}"


async def research_dimension(dimension: str, request: str) -> tuple[str, AgentRunResult | None]:
    """Run one researcher, tagging its result with the dimension so completions stay identifiable.

    Catches its own failure and returns ``(dimension, None)`` so a caller consuming results as they
    complete can flip that row to failed the instant this researcher dies — a failed dimension
    degrades the answer, never the turn.
    """
    try:
        return dimension, await researcher_agent.run(researcher_prompt(dimension, request))
    except Exception:  # noqa: BLE001 — a failed source degrades the brief, not the turn
        return dimension, None


def findings_brief(findings: dict[str, ResearchFindings]) -> str:
    """The fan-out's combined findings, rendered as the markdown brief handed to the concierge."""
    sections = []
    for dimension, f in findings.items():
        highlights = "\n".join(f"- {h}" for h in f.highlights)
        sources = "\n".join(f"- {s}" for s in f.sources)
        sections.append(f"## {RESEARCH_DIMENSIONS[dimension]}\n{f.headline}\n{highlights}\nSources:\n{sources}")
    return "\n\n".join(sections)


def concierge_brief(request: str, findings: dict[str, ResearchFindings]) -> str:
    """The first-turn concierge prompt: the user's request plus the researchers' brief."""
    return (
        f"{request}\n\n"
        "Background researchers already gathered these findings — build on them:\n\n"
        f"{findings_brief(findings)}"
    )


# --------------------------------------------------------------------------------------------------
# The classifiers — closed-label taxonomies the application wires up as write-time Annotators
# --------------------------------------------------------------------------------------------------

IntentLabel = Literal["plan_trip", "refine_trip", "logistics", "smalltalk"]
INTENT_LABELS: tuple[str, ...] = get_args(IntentLabel)

INTENT_INSTRUCTIONS = """\
Classify the intent of ONE user message in a trip-planning chat. Labels:
- plan_trip: asks to plan a trip (or a new trip) from scratch — destination research from zero.
- refine_trip: adjusts or continues a plan already in motion (dates, budget, swap a hotel).
- logistics: a narrow practical question — visas, transfers, packing, calendars, files.
- smalltalk: greetings, thanks, or anything that is not trip planning.
Answer with exactly one label.
"""

TopicLabel = Literal["flights", "stays", "activities", "budget", "food", "visas", "other"]
TOPIC_LABELS: tuple[str, ...] = get_args(TopicLabel)

TOPIC_INSTRUCTIONS = """\
Label which trip aspects a planning conversation currently covers. Pick one main topic (the
aspect most of the recent discussion is about) and any additional topics genuinely discussed —
not merely mentioned in passing. Use "other" only when nothing else fits.
"""

StageLabel = Literal["dreaming", "comparing", "deciding", "booked"]
STAGE_LABELS: tuple[str, ...] = get_args(StageLabel)

STAGE_INSTRUCTIONS = """\
Judge how far along a trip-planning conversation is. Labels:
- dreaming: no concrete destination or dates yet — still exploring ideas.
- comparing: concrete options are on the table and being weighed against each other.
- deciding: the user has converged on a choice and is working out the final details.
- booked: the user says something is actually booked or purchased.
Answer with exactly one label.
"""


class TopicClassification(BaseModel):
    main_topic: TopicLabel
    additional_topics: list[TopicLabel] = []


_intent_agent = Agent(MODEL, output_type=IntentLabel, instructions=INTENT_INSTRUCTIONS)
_topic_agent = Agent(MODEL, output_type=TopicClassification, instructions=TOPIC_INSTRUCTIONS)
_stage_agent = Agent(MODEL, output_type=StageLabel, instructions=STAGE_INSTRUCTIONS)


async def classify_intent(message: str) -> str:
    """Label ONE user message — a per-message, before-phase dimension."""
    return (await _intent_agent.run(message)).output


async def classify_topics(conversation: str) -> list[str]:
    """Ranked topic labels for the whole conversation, main first — an after-phase dimension."""
    output = (await _topic_agent.run(conversation)).output
    return [output.main_topic, *(t for t in output.additional_topics if t != output.main_topic)]


async def classify_stage(conversation: str) -> str:
    """How far along the planning is — an after-phase dimension the epilogue reacts to."""
    return (await _stage_agent.run(conversation)).output


# --------------------------------------------------------------------------------------------------
# The application — the agents above, wired into ragbits
# --------------------------------------------------------------------------------------------------

app = rb2.create_app()

# Behind the launcher (`mise run dev`) sign-in is the launcher's, and this directory's `ragbits.toml`
# offers a developer sign-in there (ADR 0167). Declaring `DeveloperSignInProvider` is the
# application's half: undeclared, the login hook refuses it. Without a launcher it offers no button,
# and it refuses every sign-in while BASE_URL is not local. The installed issuers (Google, when its
# variables are set) stay as installing rb2-auth alone would configure them.
#
# The developer page's roles are the application's; the hook automatically
# names the launcher console role (ADR 0195), so a developer described as `admin` administers
# the console too. Everyone else gets no opinion, and the role an operator set stands.
app.configure(
    [
        auth(
            providers=[*installed_providers_from_env(), DeveloperSignInProvider()],
            console_role=lambda user: "admin" if "admin" in user.metadata.get("roles", ()) else None,
        )
    ]
)

# Every Google-backed piece (SSO sign-in, the calendar connection) needs GOOGLE_CLIENT_ID/
# GOOGLE_CLIENT_SECRET. Declaring the connection without them would fail the framework's boot-time
# connection validation, so the example checks once up front and degrades instead of dying: no
# credentials means no calendar capability and no cookie sign-in — `server.py` warns and hands out
# an invitation link so the app stays usable.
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
    app.configure([conns])
else:
    conns = None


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


# The application's, not the web channel's: the request gate judges every turn against it, and the
# web channel publishes it as the composer's file picker. Uploads ride the trailing user message.
app.set_uploads(True)


# --- Write-time annotations: three closed-label dimensions across both phases (ADR 0010) -----


async def _classify_intent(turn: TurnText) -> str:
    # Per-message: labels only what the user just said, so the agent function can act on it.
    return await classify_intent(turn.user_text or "")


async def _classify_topics(turn: TurnText) -> list[str]:
    return await classify_topics(turn.conversation or turn.user_text or "")


async def _classify_stage(turn: TurnText) -> str:
    return await classify_stage(turn.conversation or turn.user_text or "")


app.configure(
    [
        annotations(
            # before: classified pre-response, handed to the agent via before_labels().
            intent=Annotator(
                labels=INTENT_LABELS, classify=_classify_intent, render=single_label, phase="before", version="v1"
            ),
            # after: classified post-commit, off the latency path (they can see the reply).
            topic=Annotator(labels=TOPIC_LABELS, classify=_classify_topics, version="v1"),
            stage=Annotator(labels=STAGE_LABELS, classify=_classify_stage, render=single_label, version="v1"),
        )
    ]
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


app.configure([rb2.tool_console(ConciergeTools())])


# --------------------------------------------------------------------------------------------------
# Standalone chatbot
# --------------------------------------------------------------------------------------------------


async def chat() -> None:
    print("Trip concierge. Type 'exit' or 'quit' (or Ctrl-D) to stop.\n")

    deps = TripDeps()
    message_history = []
    pending_input = " ".join(sys.argv[1:])
    first_turn = True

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
        if first_turn:
            # The same fan-out the server renders as a live subagent card, printed instead.
            print("[research] fanning out:", ", ".join(RESEARCH_DIMENSIONS.values()))
            results = await asyncio.gather(*(research_dimension(d, user_input) for d in RESEARCH_DIMENSIONS))
            findings = {d: r.output for d, r in results if r is not None}
            for dimension, f in findings.items():
                print(f"[research] {dimension}: {f.headline}")
            prompt = concierge_brief(user_input, findings) if findings else user_input
            first_turn = False
        else:
            prompt = user_input

        result = await concierge_agent.run(prompt, deps=deps, message_history=message_history)
        message_history = result.all_messages()

        print(f"\n{'=' * 88}\nAssistant: {result.output}\n")


if __name__ == "__main__":
    asyncio.run(chat())
