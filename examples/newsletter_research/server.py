"""Serve the newsletter research pipeline from ``agent.py`` through the ragbits AG-UI server.

The "bring your own agent" flow, for a multi-agent pipeline:

1. ``rb2.create_app()`` builds the application; ``@app.agent`` registers a plain async-generator
   function as an agent. It receives the turn's ``user_input`` (here: the reader's interests), the
   replayed ``agui_history``, the conversation's framework-native ``agent_history``, the
   ``user_context`` (tenant/conversation/run ids), and the UI's ``settings``.
2. The turn runs the research stages (monitor → dedupe → score → deep-read) as awaited sub-runs, then
   yields the *native* Pydantic AI event stream of the writer agent drafting the issue
   (``Agent.run_stream_events``); ``rb2-adapters-pydantic`` translates it to AG-UI events over
   SSE and captures usage for persistence. (Running several sub-runs inside one served turn is the
   same multi-run-turn shape the ``product_review`` example used.)
3. ``app.set_*`` configures what the frontend renders, served from ``GET /api/config``.
4. ``app.run()`` serves it on the API the ragbits frontend speaks (default :8100).

WHAT THIS CAN'T DO YET (framework gaps — the point of this example)
-------------------------------------------------------------------
- **A run is HTTP-triggered only.** This serves a *manual* "draft an issue now" turn. The intended
  design is a scheduled run ("every Monday 08:00") plus event triggers, with pipeline-grain
  idempotency so a crashed run doesn't double-cover a paper — none of which the framework can
  express. See @nb/task/0051.
- **No persistent interest profile / coverage ledger.** The pipeline falls back to an ephemeral
  in-memory profile, so each served turn starts from zero and cannot dedupe against last week. See
  @nb/task/0050.
- **No enforced budget.** Deep-read fan-out is capped by a fixed constant, not degraded against a
  live per-run token/cost budget. See @nb/task/0053.
- **No eval harness.** Nothing scores the drafted summaries against their sources or gates a model
  swap. See @nb/task/0052. (The stubs print a banner each time they fall back — watch stderr.)

Run (workspace venv — no database service needed; storage is an embedded file created on first run):

    uv run examples/newsletter_research/server.py

then start the frontend (``cd frontend && npm run dev:chat``) and chat at http://localhost:5173.
Needs ``OPENAI_API_KEY`` (or ``PYDANTIC_AI_MODEL=anthropic:...`` + ``ANTHROPIC_API_KEY``).

Or just run ``mise r examples:newsletter-research`` to start both at once.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import rb2

# Runnable as a script: examples/newsletter_research/ is sys.path[0], so the sibling agent imports as-is.
from agent import research, writer_agent, writer_prompt
from pydantic_ai import AgentRunResultEvent
from pydantic_ai.messages import AgentStreamEvent, ModelMessage

app = rb2.create_app()


@app.agent(name="newsletter")
async def newsletter(
    user_input: str,
    agui_history: list[Any],
    agent_history: list[ModelMessage],
    user_context: rb2.UserContext,
    settings: dict,
) -> AsyncIterator[AgentStreamEvent | AgentRunResultEvent]:
    """One turn: research the reader's interests, then stream the writer drafting the issue.

    The tenant would scope the (currently ephemeral) profile store once @nb/task/0050 lands; today it
    only labels the run.
    """
    interests = [t.strip() for t in user_input.split(",") if t.strip()] or ["large language models"]
    tenant = getattr(user_context, "tenant", "demo")

    # Research stages run as sub-runs; their announced framework-gap fallbacks print to the server log.
    profile, _covered, deep_reads = await research(interests, tenant=tenant)

    # Stream the final drafting as the turn's native event stream.
    async with writer_agent.run_stream_events(
        writer_prompt(profile, deep_reads), message_history=agent_history
    ) as events:
        async for event in events:
            yield event


app.set_welcome(
    title="What should this week's issue cover?",
    message="Give me your interests (comma-separated) — I monitor arXiv/HF/blogs, deep-read the top "
    "papers, and draft the issue. Watch the draft stream in.",
)
app.set_conversation_starters(
    [
        "LLM agents, evals, retrieval-augmented generation",
        "diffusion models, image generation, video",
        "efficient inference, quantization, long context",
    ]
)
app.set_themes(["deepsense", "deepsense-dark", "default"], default="ragbits")


if __name__ == "__main__":
    app.run()
