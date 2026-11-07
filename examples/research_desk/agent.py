"""Research desk — one orchestrator delegating to sub-agents written in two SDKs (ADR 0244).

- ``researcher`` is a Pydantic AI ``Agent`` with a web search tool. It takes a typed ``Brief`` and
  answers with typed ``Findings``.
- ``reviewer`` is an OpenAI Agents SDK ``Agent`` that checks a draft against the findings. It takes
  one task string and answers with a typed ``Verdict``.
- ``desk`` is the Pydantic AI orchestrator. Each sub-agent is one of its tools, through
  ``rb2.adapters.pydantic.subagent_tool``.

Each sub-agent is declared by registering it: ``app.subagent(sdk_agent, name=..., description=...)``.
That makes it a tool another agent can call, and lists it on the launcher console's **Sub-agents**
page, where an operator can run it on its own. When the desk delegates, the sub-agent's run streams
into the conversation as it happens. The chat shows the turn's sub-agents in a tray above the
composer, and each one opens to its own text, tool calls and structured output. Their model calls
bill the turn as ``purpose="subagent"``.

Needs ``OPENAI_API_KEY`` for both SDKs. ``PYDANTIC_AI_MODEL`` and ``OPENAI_AGENTS_MODEL`` pick the
models.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from typing import Any, Literal

import rb2
from agents import Agent as OpenAIAgent
from ddgs.ddgs import DDGS
from dotenv import load_dotenv
from pydantic import BaseModel, Field
from pydantic_ai import Agent, AgentRunResultEvent
from pydantic_ai.messages import AgentStreamEvent, ModelMessage
from rb2.adapters.pydantic import subagent_tool

load_dotenv()

MODEL = os.getenv("PYDANTIC_AI_MODEL", "openai:gpt-4o-mini")
OPENAI_AGENTS_MODEL = os.getenv("OPENAI_AGENTS_MODEL", "gpt-4o-mini")

app = rb2.create_app()


def web_search(query: str) -> list[dict]:
    """Search the web and return the top results (title, url, snippet) for the given query."""
    results = DDGS().text(query, max_results=5)
    return [{"title": r["title"], "url": r["href"], "snippet": r["body"]} for r in results]


# --- The researcher: Pydantic AI, typed in and typed out ----------------------------------------


class Brief(BaseModel):
    question: str = Field(description="The one question to research, phrased so it stands on its own.")
    angle: str = Field(description="What to focus on, e.g. 'costs', 'risks', 'recent changes'.")


class Findings(BaseModel):
    headline: str = Field(description="The answer in one line.")
    key_points: list[str] = Field(description="Three to five concrete points, each with a number or a name.")
    sources: list[str] = Field(description="The URLs the points came from.")
    confidence: Literal["low", "medium", "high"]


researcher = app.subagent(
    Agent(
        MODEL,
        output_type=Findings,
        instructions=(
            "You research ONE question from one angle. Search several times with different phrasing, "
            "then report only what the results support. Thin results mean low confidence; never pad."
        ),
        tools=[web_search],
    ),
    name="researcher",
    label="Researcher",
    description="Research one question from one angle on the web and return sourced findings.",
    input_type=Brief,
)


# --- The reviewer: OpenAI Agents SDK, a task string in, a typed verdict out ---------------------


class Verdict(BaseModel):
    verdict: Literal["supported", "weak", "unsupported"]
    problems: list[str] = Field(description="Each claim the findings do not support, quoted.")
    suggestion: str = Field(description="The one change that would most improve the draft.")


reviewer = app.subagent(
    OpenAIAgent(
        name="reviewer",
        model=OPENAI_AGENTS_MODEL,
        output_type=Verdict,
        instructions=(
            "You review a draft answer against the research findings it was written from. Flag every "
            "claim the findings do not support. Be strict and brief."
        ),
    ),
    name="reviewer",
    label="Reviewer",
    description=(
        "Check a draft answer against the findings it rests on. Pass the draft and the findings together as the task."
    ),
)


# --- The desk: the conversation's agent, delegating through tools -------------------------------

desk = Agent(
    MODEL,
    instructions=(
        "You are a research desk. For a question that needs facts, split it into two or three angles and "
        "call `researcher` once per angle, in parallel. Draft an answer from the findings, then call "
        "`reviewer` with the draft and the findings. Fix what it flags, and answer with the sources. "
        "For small talk, answer directly."
    ),
    tools=[subagent_tool(researcher), subagent_tool(reviewer)],
)


@app.agent(name="research-desk")
async def research_desk(
    user_input: str,
    agui_history: list[Any],
    agent_history: list[ModelMessage],
    user_context: rb2.UserContext,
    settings: dict,
) -> AsyncIterator[AgentStreamEvent | AgentRunResultEvent]:
    """One turn, as the desk's native Pydantic AI event stream. The sub-agents stream on their own."""
    async with desk.run_stream_events(user_input, message_history=agent_history) as events:
        async for event in events:
            yield event
