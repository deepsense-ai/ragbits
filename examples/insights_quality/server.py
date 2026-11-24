"""Insights quality — one support agent with the whole quality workflow configured (epic #504).

Everything the console's Insights area presents is switched on here, by the application, through
``app.configure([...])``:

- **analytics** with a shipped Insights layout (``InsightsLayout``) the dashboard opens with;
- **annotations**: two declared closed-label dimensions, ``topic`` and ``outcome``;
- **evaluations**: a deterministic metric and an LLM judge. The judge runs offline by default (a
  fake, deterministic client); set ``INSIGHTS_JUDGE_MODEL`` (e.g. ``openai:gpt-4.1-mini``) and the
  provider's key in the server environment for a live judge — the key never reaches the console;
- **feedback** with the optional 0-5 conversation rating (``conversation_rating=True``);
- **simulations** against a registered, offline test target — never a production conversation.

The agent itself is scripted, so the example needs no API key and answers the same way every time.
An evaluation definition, dimensions previews, ratings and simulation runs are what an operator and
the people chatting create; nothing is pre-seeded into those stores. The one illustrative table,
``insights_demo.sample_week``, is clearly titled as such and is never mixed with real traffic
(``INSIGHTS_ILLUSTRATIVE=0`` leaves it out).

Run it behind the launcher (sign in on the developer page with the role ``admin``):

    mise run dev insights_quality      # chat at http://localhost:8000/, console at /admin/

The walkthrough is in ``README.md`` next to this file.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from typing import Any

import rb2
from pydantic_ai import Agent, AgentRunResultEvent
from pydantic_ai.messages import AgentStreamEvent, ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from rb2.analytics import Column, Dataset, DatasetResult, DefaultPanel, InsightsLayout, analytics
from rb2.annotations import Annotator, TurnText, single_label
from rb2.annotations.serve import annotations
from rb2.evaluations import Conversation, JudgeRequest, Metric, evaluations, llm_judge
from rb2.feedback import feedback
from rb2.simulations import ScriptedSimulatedUser, SimulationTarget, TargetReply, TargetRequest, simulations
from rb2.web import WebChannel

AGENT = "support"

# A function-shaped agent is a path ragbits cannot credential-screen, and is refused by default. This
# scripted agent has no tools and handles no credentials, so there is nothing to screen; say so
# explicitly, as examples/desktop_signin does (a deployment with tools uses Ragbits ToolSpecs instead).
os.environ.setdefault("RAGBITS_SCREENING_FAILURE_POLICY", "fail_open")

# --------------------------------------------------------------------------------------------------
# The agent: scripted replies about Acme's refund policy
# --------------------------------------------------------------------------------------------------

POLICY = "Unused items can be returned within 30 days of delivery for a full refund."


def answer(text: str) -> str:
    """The support agent's deterministic reply to one message."""
    words = text.casefold()
    if "refund" in words or "return" in words:
        return f"{POLICY} Please keep your receipt as proof of purchase."
    if "invoice" in words or "bill" in words:
        return "Invoices are under Billing, History; each downloads as a PDF."
    if "password" in words or "sign in" in words:
        return "Use Forgot password on the sign-in page; the link is valid for 30 minutes."
    return "I can help with refunds, invoices and signing in."


def _last_user_text(messages: list[ModelMessage]) -> str:
    for message in reversed(messages):
        for part in reversed(getattr(message, "parts", ())):
            if getattr(part, "part_kind", "") == "user-prompt" and isinstance(part.content, str):
                return part.content
    return ""


def _scripted(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    return ModelResponse(parts=[TextPart(answer(_last_user_text(messages)))])


async def _scripted_stream(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str]:
    yield answer(_last_user_text(messages))


agent = Agent(
    FunctionModel(_scripted, stream_function=_scripted_stream), instructions="You are Acme's support assistant."
)

# --------------------------------------------------------------------------------------------------
# annotations — two closed label sets, classified after every turn
# --------------------------------------------------------------------------------------------------

TOPICS = ("refunds", "billing", "account_access", "other")
OUTCOMES = ("answered", "deflected")


async def classify_topic(turn: TurnText) -> str:
    text = (turn.user_text or "").casefold()
    for label, words in {
        "refunds": ("refund", "return"),
        "billing": ("invoice", "bill"),
        "account_access": ("password", "sign in"),
    }.items():
        if any(word in text for word in words):
            return label
    return "other"


async def classify_outcome(turn: TurnText) -> str:
    return "deflected" if "I can help with" in (turn.assistant_text or "") else "answered"


# --------------------------------------------------------------------------------------------------
# evaluations — one deterministic metric, one LLM judge
# --------------------------------------------------------------------------------------------------


async def states_the_policy(conversation: Conversation) -> float:
    """1 when an assistant reply states the 30-day refund window, else 0."""
    return float(any(m.role == "assistant" and "30 days" in m.text for m in conversation.messages))


async def offline_judge(request: JudgeRequest) -> dict[str, Any]:
    """A deterministic stand-in for a model: 5 when the reply states the policy, 2 when it deflects.

    A transcript containing ``gibberish`` makes it answer outside the scale — which the judge
    records as an error, never as a score — so the error path is visible in the demo too.
    """
    transcript = request.transcript.casefold()
    if "gibberish" in transcript:
        return {"score": 42}
    return {"score": 5 if "30 days" in transcript else 2}


def helpfulness_judge(client: Any = None) -> Metric:
    model = os.environ.get("INSIGHTS_JUDGE_MODEL")
    return llm_judge(
        "helpfulness",
        "Helpfulness judge",
        rubric=(
            "Score 1-5 how well the assistant resolved the customer's request: 5 a complete, correct "
            "answer; 3 partly helpful; 1 unhelpful or wrong."
        ),
        scale=(1, 5),
        version="helpfulness@1",
        # Server-side only: a live model reads its key from the provider's environment variable.
        model=model,
        client=None if model and client is None else (client or offline_judge),
        timeout=20,
        retries=1,
        concurrency=2,
    )


# --------------------------------------------------------------------------------------------------
# simulations — a registered, offline test target
# --------------------------------------------------------------------------------------------------


async def staging_target(request: TargetRequest) -> TargetReply:
    """The same scripted agent, reached as a test target: a fresh, isolated conversation per run."""
    return TargetReply(text=answer(request.message), input_tokens=0, output_tokens=0)


# --------------------------------------------------------------------------------------------------
# An illustrative table — titled as such, never mixed with real traffic
# --------------------------------------------------------------------------------------------------

EPOCH = datetime(2026, 11, 2, tzinfo=timezone.utc)


def illustrative_week() -> list[dict[str, Any]]:
    """Seven fixed days of made-up volumes, so a fresh dashboard is not empty. Not real data."""
    volumes = (14, 22, 19, 25, 31, 9, 6)
    return [
        {"day": EPOCH + timedelta(days=offset), "conversations": volume, "illustrative": True}
        for offset, volume in enumerate(volumes)
    ]


def sample_week(query, context) -> DatasetResult:
    rows = [row for row in illustrative_week() if query.matches(row)]
    return DatasetResult(rows=rows[: query.limit], truncated=len(rows) > query.limit, total_rows=len(rows))


ILLUSTRATIVE = Dataset(
    id="insights_demo.sample_week",
    title="Illustrative sample — not real traffic",
    description="Fixed, made-up daily volumes shipped with the example. Every row has illustrative=true.",
    columns=[
        Column("day", "datetime", title="Day", role="time"),
        Column("conversations", "integer", title="Conversations (illustrative)", role="value"),
        Column("illustrative", "boolean", title="Illustrative"),
    ],
    panels=[
        DefaultPanel(
            id="illustrative-volume",
            title="Illustrative volume (sample data)",
            plugin="Y Bar",
            columns=("conversations",),
            group_by=("day",),
            aggregates={"conversations": "sum"},
            order=100,
        )
    ],
    provider=sample_week,
)

LAYOUT = InsightsLayout(
    title="Support quality",
    panels=(
        "evaluations.scores/pass-rate",
        "evaluations.scores/mean-score-per-agent",
        "evaluations.scores/score-errors",
        "feedback.conversation_ratings/rating-distribution",
        "annotation-label-distribution",
        "simulations.runs/outcomes-per-target",
    ),
)


# --------------------------------------------------------------------------------------------------
# The application
# --------------------------------------------------------------------------------------------------


def extensions(*, judge_client: Any = None, illustrative: bool | None = None) -> list:
    """Every Insights extension this example configures, in one place."""
    if illustrative is None:
        illustrative = os.environ.get("INSIGHTS_ILLUSTRATIVE", "1") != "0"
    return [
        annotations(
            topic=Annotator(labels=TOPICS, classify=classify_topic, render=single_label, version="v1"),
            outcome=Annotator(labels=OUTCOMES, classify=classify_outcome, render=single_label, version="v1"),
        ),
        analytics(datasets=[ILLUSTRATIVE] if illustrative else [], insights=LAYOUT),
        evaluations(
            Metric(
                "states_policy", "States the refund policy", states_the_policy, version="1", scale_min=0, scale_max=1
            ),
            helpfulness_judge(judge_client),
            providers=False,
        ),
        feedback(conversation_rating=True),
        simulations(
            SimulationTarget(
                id="support-staging",
                title="Support agent · offline test target",
                description="The scripted support agent as an isolated test target. No model calls.",
                respond=staging_target,
                simulated_user=ScriptedSimulatedUser(),
            ),
            max_concurrent=2,
        ),
    ]


def build(*, judge_client: Any = None, illustrative: bool | None = None, sign_in: bool = True) -> rb2.RagbitsApp:
    app = rb2.create_app()
    app.add_channel(
        WebChannel()
        .set_frontend(os.environ.get("RAGBITS_FRONTEND_DIST"))
        .set_title("Acme Support · Insights demo")
        .set_welcome(title="How can we help?", message="Ask about refunds, invoices or signing in.")
        .set_conversation_starters(
            ["I'd like a refund for my kettle", "Where do I find my invoice?", "I can't sign in", "Tell me a joke"]
        )
    )

    @app.agent(name=AGENT)
    async def support(
        user_input: str,
        agui_history: list[Any],
        agent_history: list[ModelMessage],
        user_context: rb2.UserContext,
        settings: dict,
    ) -> AsyncIterator[AgentStreamEvent | AgentRunResultEvent]:
        async with agent.run_stream_events(user_input, message_history=agent_history) as events:
            async for event in events:
                yield event

    configured = extensions(judge_client=judge_client, illustrative=illustrative)
    if sign_in:
        from rb2.auth import DeveloperSignInProvider, auth

        if os.environ.get("INSIGHTS_SIGN_IN", "developer") == "accounts":
            # Hosted (serve.sh): the launcher's email-and-password accounts are the only way in.
            configured.insert(0, auth())
        else:
            # Local `mise run dev`: the developer page signs anyone in under any role.
            configured.insert(
                0,
                auth(
                    providers=[DeveloperSignInProvider()],
                    console_role=lambda user: "admin" if "admin" in user.metadata.get("roles", ()) else None,
                ),
            )
    app.configure(configured)
    return app


if __name__ == "__main__":
    build().run()
