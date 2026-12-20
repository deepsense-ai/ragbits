"""Acme Helpdesk — the extension tour: one support agent with every shipped extension switched on.

The website's extension pages each turn one extension on in this file, and their screenshots are
taken from it. The model is scripted (``scripted_model.py``), so the tour runs with
no API key and answers the same way every time; set ``PYDANTIC_AI_MODEL`` to use a real one.

Run it behind the launcher, which owns sign-in and serves the console:

    mise run dev extension_tour        # chat at http://localhost:8000/, console at /admin/

Sign in on the developer page with the role ``admin`` to see every console page.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import sys
import wave
from collections.abc import AsyncIterator
from io import BytesIO, StringIO
from pathlib import Path
from typing import Any, Literal

import rb2
from pydantic import BaseModel, Field
from pydantic_ai import Agent, AgentRunResultEvent
from pydantic_ai.messages import AgentStreamEvent, ModelMessage
from rb2 import annotations_card
from rb2.adapters.pydantic import RagbitsTools, build_input

# --- the extensions, one import each ---------------------------------------------------------------
from rb2.analytics import analytics
from rb2.annotations import Annotator, TurnText, single_label
from rb2.annotations.serve import annotations
from rb2.auth import DeveloperSignInProvider, auth
from rb2.breakdown import Section, Template, breakdown
from rb2.bugreports import bugreports
from rb2.connections import StaticApiKeyResolver, connections
from rb2.evaluations import Metric, evaluations
from rb2.feedback import FeedbackRequest, feedback
from rb2.files import files, register_generated_file
from rb2.memory import FernetMemoryCipher, MemoryPolicy, explicit_request_extractor, memory
from rb2.onboarding import onboarding
from rb2.permissions import permissions
from rb2.pets import Achievement
from rb2.pets import extension as pets
from rb2.search import search
from rb2.settings import settings as settings_form
from rb2.shares import shares
from rb2.simulations import ScriptedSimulatedUser, SimulationTarget, TargetReply, TargetRequest, simulations
from rb2.skills import skills
from rb2.vector_store import IndexSpec, TextRecord, TextSearchQuery, vector_store
from rb2.voice import Audio, voice
from rb2.web import WebChannel
from rb2.workflows import MemoryConfigStore, MemoryRunHistory, workflows
from scripted_model import scripted_model

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "workflow_ops"))
from ops import registrations as ops_workflows  # noqa: E402  # the workflow_ops example's two workflows

MODEL = os.getenv("PYDANTIC_AI_MODEL") or scripted_model()

app = rb2.create_app()

# --------------------------------------------------------------------------------------------------
# The web channel: title, welcome and starters
# --------------------------------------------------------------------------------------------------

app.add_channel(
    WebChannel()
    .set_frontend(os.environ.get("RAGBITS_FRONTEND_DIST"))
    .set_title("Acme Helpdesk")
    .set_themes(["deepsense-dark", "deepsense"], default="deepsense-dark")
    .set_welcome(title="How can we help?", message="Orders, refunds, plans and your account — ask away.")
    .set_conversation_starters(
        [
            "Where is my order A-10432?",
            "I'd like a refund for order A-10432",
            "Break down our migration to the Pro plan",
            "Export this week's support report",
        ]
    )
)
app.set_uploads(True)

# --------------------------------------------------------------------------------------------------
# auth — the developer sign-in the launcher offers, and who administers the console
# --------------------------------------------------------------------------------------------------

app.configure(
    [
        auth(
            providers=[DeveloperSignInProvider()],
            console_role=lambda user: "admin" if "admin" in user.metadata.get("roles", ()) else None,
        )
    ]
)

# --------------------------------------------------------------------------------------------------
# settings — a per-user form, handed to every turn
# --------------------------------------------------------------------------------------------------


class Preferences(BaseModel):
    """How this person likes their answers."""

    tone: Literal["friendly", "concise", "formal"] = Field("friendly", title="Tone")
    language: Literal["English", "Polski", "Deutsch"] = Field("English", title="Answer in")
    cite_sources: bool = Field(True, title="Cite help-centre articles")


# --------------------------------------------------------------------------------------------------
# connections — the order system, behind a project key the model never sees
# --------------------------------------------------------------------------------------------------

os.environ.setdefault("ACME_ORDERS_KEY", "demo-key")  # a real deployment sets this in its environment

conns = connections()
conns.add(
    "acme-orders",
    display_name="Acme Orders",
    description="Look up orders, deliveries and refunds.",
    resolver=StaticApiKeyResolver(env_var="ACME_ORDERS_KEY"),
)

ORDERS = {
    "A-10432": {"item": "Acme Kettle Pro", "status": "delivered", "when": "3 November", "signed_by": "J. Kowalski"},
    "A-10511": {"item": "Acme Toaster Duo", "status": "in transit", "when": "due 13 November", "signed_by": "—"},
}


@conns.tools("acme-orders")
class OrderTools:
    """Every public async method is a tool; ``credential`` is the resolved key, never shown to the model."""

    def __init__(self, credential: str) -> None:
        self._key = credential

    async def lookup_order(self, order_id: str) -> str:
        """Look up one order by its id (``A-12345``): the item, its status and the delivery."""
        order = ORDERS.get(order_id.upper())
        return json.dumps({"order_id": order_id.upper(), **order}) if order else f"No order {order_id}."


# --------------------------------------------------------------------------------------------------
# vector_store — the help centre, searched by meaning
# --------------------------------------------------------------------------------------------------


class HashingEmbedder:
    """A tiny offline embedding: hashed bag of words. Swap in your embedding model's client."""

    dimensions = 64

    def _embed(self, text: str) -> list[float]:
        vector = [0.0] * self.dimensions
        for word in re.findall(r"\w+", text.casefold()):
            vector[int(hashlib.sha1(word.encode()).hexdigest(), 16) % self.dimensions] += 1.0
        norm = math.sqrt(sum(v * v for v in vector)) or 1.0
        return [v / norm for v in vector]

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._embed(t) for t in texts]

    async def embed_query(self, text: str) -> list[float]:
        return self._embed(text)


HELP_CENTRE = [
    (
        "reset-password",
        "Resetting your password",
        "Open Settings, Security, Reset password, or use Forgot password on the sign-in page. "
        "The link is valid for 30 minutes.",
    ),
    (
        "sso-setup",
        "Setting up SSO",
        "Pro plans connect Okta, Entra ID or Google Workspace under Settings, Security, Single sign-on.",
    ),
    ("invoices", "Finding your invoices", "Invoices are under Billing, History. Each one downloads as a PDF."),
    ("refund-window", "Refund window", "Unused items can be returned within 30 days of delivery for a full refund."),
    (
        "pro-plan",
        "What Pro includes",
        "SSO with SCIM, 1 TB storage, priority support with a 4-hour response time, audit log export.",
    ),
]

_help_store: Any = None
# One lock per tenant: an index exists from `create_index` on but is empty until `upsert_text` commits,
# so a caller that only checked for the index could search it in between and find nothing.
_index_locks: dict[str, asyncio.Lock] = {}


async def seed_help_centre(task: rb2.TaskContext) -> None:
    """Keep the store the extension's lifespan yielded, and index the help centre for the default tenant."""
    global _help_store
    _help_store = task.runtime.extension_state("vector_store")
    await _ensure_index(rb2.config.default_tenant())
    task.ready()


async def _ensure_index(tenant: str) -> None:
    """Return once the tenant's help-centre index holds the articles, creating and filling it if not."""
    async with _index_locks.setdefault(tenant, asyncio.Lock()):
        index = next((i for i in await _help_store.indexes(tenant) if i.id == "help-centre"), None)
        if index is not None and index.count:
            return
        if index is None:
            await _help_store.create_index(
                tenant,
                IndexSpec(
                    id="help-centre", dimensions=HashingEmbedder.dimensions, description="Acme help-centre articles"
                ),
            )
        # One write: the index is either empty (a fill that failed, refilled here) or holds every article.
        await _help_store.upsert_text(
            tenant,
            "help-centre",
            [
                TextRecord(id=slug, text=f"{title}. {body}", metadata={"title": title})
                for slug, title, body in HELP_CENTRE
            ],
        )


app.background("seed_help_centre", seed_help_centre)
help_centre_seeded = app.task("seed_help_centre")


# --------------------------------------------------------------------------------------------------
# The agent: plain Pydantic AI, with the turn's capability attached
# --------------------------------------------------------------------------------------------------

INSTRUCTIONS = "You are Acme Helpdesk, the support assistant for Acme's customers."

# RagbitsTools() gives the agent every tool an extension offers this turn; context=True also hands it
# their context blocks — the person's memory, the skill menu, a /skill they picked, the breakdown.
agent = Agent(MODEL, instructions=INSTRUCTIONS, capabilities=[RagbitsTools(context=True)], defer_model_check=True)


@agent.tool_plain
async def search_docs(query: str) -> str:
    """Search the Acme help centre by meaning and return the best matching articles."""
    await help_centre_seeded.wait(timeout=30)  # a turn can arrive before the task has picked up the store
    context = rb2.current_context()
    if context is None:
        raise RuntimeError("search_docs requires an active turn")
    tenant = context.tenant_id
    await _ensure_index(tenant)
    hits = await _help_store.search_text(tenant, "help-centre", TextSearchQuery(text=query, limit=3))
    return "\n".join(f"- {hit.record.metadata.get('title')}: {hit.record.text}" for hit in hits)


@agent.tool_plain
async def export_report(title: str) -> str:
    """Build this week's support summary as a CSV the user can download."""
    rows = StringIO()
    rows.write("day,conversations,resolved,refunds\n")
    for day, n, r, f in [
        ("Mon", 22, 20, 3),
        ("Tue", 25, 23, 2),
        ("Wed", 19, 17, 4),
        ("Thu", 31, 28, 2),
        ("Fri", 31, 28, 1),
    ]:
        rows.write(f"{day},{n},{r},{f}\n")
    stored = await register_generated_file("weekly-support-summary.csv", rows.getvalue().encode(), "text/csv")
    return f"Created {stored.filename}"


@app.agent(name="helpdesk")
async def helpdesk(
    user_input: str,
    agui_history: list[Any],
    agent_history: list[ModelMessage],
    user_context: rb2.UserContext,
    settings: dict,
) -> AsyncIterator[AgentStreamEvent | AgentRunResultEvent]:
    """One turn. ``settings`` is the user's Preferences; the tools and context come from ``RagbitsTools``."""
    prompt = (
        f"{user_input}\n\n(Answer in {settings.get('language', 'English')}, {settings.get('tone', 'friendly')} tone.)"
    )
    async with agent.run_stream_events(
        build_input(prompt if os.getenv("PYDANTIC_AI_MODEL") else user_input, user_context),
        message_history=agent_history,
    ) as events:
        async for event in events:
            yield event


# --------------------------------------------------------------------------------------------------
# annotations — closed-label classification of every turn, counted by analytics
# --------------------------------------------------------------------------------------------------

TOPICS = ("billing", "account_access", "product_info", "shipping", "refunds", "integrations", "complaint", "other")


async def classify_topic(turn: TurnText) -> str:
    """A keyword rule; an LLM classifier returns the same closed labels."""
    text = (turn.user_text or "").casefold()
    for label, words in {
        "refunds": ("refund", "return"),
        "shipping": ("order", "deliver", "parcel"),
        "billing": ("invoice", "report", "bill", "seat"),
        "account_access": ("password", "sso", "sign in", "remember"),
        "product_info": ("pro", "plan", "migrat"),
    }.items():
        if any(w in text for w in words):
            return label
    return "other"


async def classify_sensitive(turn: TurnText) -> str:
    """Whether the message carries something to handle with care — a label, never the content."""
    text = (turn.user_text or "").casefold()
    return "sensitive" if any(w in text for w in ("password", "card number", "iban", "pesel")) else "other"


# Show this turn's labels under the reply (a card the chat renders); inline so they are ready in time.
app.set_epilogue(annotations_card, classify_inline=True)


# --------------------------------------------------------------------------------------------------
# feedback — every thumb, handed to a sink of yours (a Slack post, a ticket, a log line)
# --------------------------------------------------------------------------------------------------

logger = logging.getLogger("extension_tour")


async def log_feedback(request: FeedbackRequest, principal: Any) -> None:
    logger.info("feedback %s on %s: %s %s", request.rating, request.message_id, request.category, request.comment or "")


# --------------------------------------------------------------------------------------------------
# evaluations — an application metric next to the built-in ones
# --------------------------------------------------------------------------------------------------


async def cites_a_source(conversation: Any) -> float:
    """1 when an assistant answer names a help-centre source, else 0."""
    return float(any(m.role == "assistant" and "Source:" in m.text for m in conversation.messages))


# --------------------------------------------------------------------------------------------------
# simulations — a test target the console can run scripted customers against
# --------------------------------------------------------------------------------------------------


async def refund_fixture(request: TargetRequest) -> TargetReply:
    message = request.message.casefold()
    if "receipt" in message or "proof" in message:
        answer = "Please provide your receipt as proof of purchase."
    elif "return" in message or "refund" in message:
        answer = "You can return your purchase within 30 days."
    else:
        answer = "I can explain the return window and the proof of purchase we need."
    return TargetReply(text=answer, input_tokens=0, output_tokens=0)


# --------------------------------------------------------------------------------------------------
# voice — a provider of your own (Voxtral and ElevenLabs ship as packages)
# --------------------------------------------------------------------------------------------------


class SilentVoice:
    """Offline stand-in: every recording reads as one sentence, every reply is half a second of silence."""

    async def transcribe(self, audio: Audio, *, language: str | None = None) -> str:
        return "Where is my order A-10432?"

    async def synthesize(self, text: str, *, voice: str | None = None) -> Audio:
        out = BytesIO()
        with wave.open(out, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(8000)
            wav.writeframes(b"\x00\x00" * 4000)
        return Audio(data=out.getvalue(), media_type="audio/wav")


# --------------------------------------------------------------------------------------------------
# Everything this app runs, in one place
# --------------------------------------------------------------------------------------------------

MEMORY_KEY = os.environ.get("MEMORY_KEY") or "s9Gm0Yc9H7ZtW1u3q5n2Yb6k8Jx4Lr0PcVfQeTgHhAk="  # demo only: set your own

app.configure(
    [
        conns,
        settings_form(form=Preferences.model_json_schema()),
        memory(cipher=FernetMemoryCipher(MEMORY_KEY), policy=MemoryPolicy(extractor=explicit_request_extractor)),
        skills(HERE / "skills"),
        feedback(sinks=[log_feedback]),
        bugreports(consent_label="This conversation contains no customer passwords or card numbers."),
        files(retention_days=30),
        search(),
        shares(org_links=True),
        onboarding(tour=True, release_notes=HERE / "release_notes"),
        breakdown(
            free="both",
            templates=[
                Template(
                    id="escalation",
                    title="Escalation",
                    description="A customer issue that needs more than one team",
                    invocation="user",
                    sections=(
                        Section(
                            id="facts", title="What happened", brief="Timeline, order ids, what the customer asked for."
                        ),
                        Section(id="owner", title="Who owns it", brief="The team and the person, and their deadline."),
                        Section(id="reply", title="Reply to the customer", brief="The message, once the fix is known."),
                    ),
                )
            ],
        ),
        permissions(
            scopes=[("reports:export", "Export support reports"), *conns.scopes()],
            roles={"team-lead": ["reports:export"]},
        ),
        pets(achievements={"whale": Achievement("Ask about a refund", words=("refund",))}),
        voice(provider=SilentVoice()),
        vector_store(embedding_strategy=HashingEmbedder()),
        annotations(
            topic=Annotator(labels=TOPICS, classify=classify_topic, render=single_label, version="v1"),
            sensitive=Annotator(
                labels=("other", "sensitive"), classify=classify_sensitive, render=single_label, version="v1"
            ),
        ),
        analytics(),
        evaluations(Metric("cites_source", "Cites a help-centre source", cites_a_source, version="1")),
        simulations(
            SimulationTarget(
                id="refund-fixture",
                title="Refund policy · offline fixture",
                description="Scripted customers against a deterministic refund agent. No model calls.",
                respond=refund_fixture,
                simulated_user=ScriptedSimulatedUser(),
            )
        ),
        workflows(*ops_workflows(), configs=MemoryConfigStore(), history=MemoryRunHistory()),
    ]
)

if __name__ == "__main__":
    app.run()
