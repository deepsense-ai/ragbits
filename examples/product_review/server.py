"""Serve the product-review aggregator from ``agent.py`` through the ragbits AG-UI server.

This is a **multi-run turn** (@nb/adr/0008): one served turn spans several Pydantic AI runs.

1. ``rb2.create_app()`` builds the application; ``@app.agent`` registers a plain
   async-generator function. It receives the turn's ``user_input``, the frontend's replayed
   ``agui_history``, the conversation's framework-native ``agent_history`` (a Pydantic AI
   ``ModelMessage`` list restored from the embedded database), the ``user_context``, and the UI ``settings``.
2. The function fans out — planner, then one reviewer per source type — and yields an
   ``AgentRunResultEvent`` for each of those non-streamed sub-runs. The ``rb2-adapters-pydantic``
   adapter finalizes on every result event, *accumulating* usage + ``llm_calls`` so the whole turn's
   cost is recorded (not just the visible run).
3. The fan-out is made **visible** as a live subagent-progress card (@nb/adr/0009): the function
   also yields native ``ACTIVITY_SNAPSHOT``/``ACTIVITY_DELTA`` events that the adapter forwards
   verbatim, so the timeline shows each subagent's status (and, on expand, its findings) as the
   research happens instead of a blank wait.
4. The **synthesizer runs last** (structured ``output_type=Synthesis``). Because it is the last run
   finalized, its history is the memory persisted for the conversation — so a follow-up turn
   (``agent_history``) continues from it. Its structured verdict is rendered to Markdown (the same
   ``render_markdown`` the CLI uses) and emitted as the visible answer, rather than streaming the raw
   ``final_result`` tool call as JSON (@nb/adr/0009).
5. ``app.set_*`` configures the frontend (welcome, starters, themes), served from ``GET /api/config``.
6. ``app.run()`` serves it on the ragbits frontend API (default :8100).

Run (workspace venv — no database service needed; storage is an embedded file created on first run):

    uv run examples/product_review/server.py

then start the frontend (``cd frontend && npm run dev:chat``) and chat at http://localhost:5173.
Needs ``OPENAI_API_KEY`` (or ``PYDANTIC_AI_MODEL=anthropic:...`` + ``ANTHROPIC_API_KEY``).

Or just run ``mise r examples:product-review`` to start both at once.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import rb2
from ag_ui.core import BaseEvent

# Runnable as a script: examples/product_review/ is sys.path[0], so the sibling agent imports as-is.
from agent import (
    SourceFindings,
    _planner_prompt,
    _reviewer_prompt,
    _synth_prompt,
    build_summary,
    planner_agent,
    render_markdown,
    reviewer_agent,
    synthesizer_agent,
)
from pydantic_ai import AgentRunResultEvent
from pydantic_ai.agent import AgentRunResult
from pydantic_ai.messages import ModelMessage

app = rb2.create_app()

# Human-readable labels for the planner's source-type vocabulary (falls back to the raw id).
_SOURCE_LABELS = {
    "expert_reviews": "Expert reviews",
    "customer_reviews": "Customer reviews",
    "forums": "Forums & communities",
}


async def _research(source_type: str, product: str, priorities: list[str]) -> tuple[str, AgentRunResult | None]:
    """Run one reviewer, tagging its result with the source type so completions stay identifiable.

    Catches its own failure and returns ``(source_type, None)`` so the caller can flip that row to
    ``failed`` the instant this reviewer dies — ``as_completed`` hands back the awaitable, not the
    source type, so a failure caught in the loop couldn't tell which row to mark.
    """
    try:
        return source_type, await reviewer_agent.run(_reviewer_prompt(product, source_type, priorities))
    except Exception:  # noqa: BLE001 — a failed source degrades the card, not the turn
        return source_type, None


@app.agent(name="product_review")
async def product_review(
    user_input: str,
    agui_history: list[Any],
    agent_history: list[ModelMessage],
    user_context: rb2.UserContext,
    settings: dict,
) -> AsyncIterator[AgentRunResultEvent | BaseEvent]:
    """One turn: plan source types, research each in parallel, then stream the synthesis.

    The fan-out is made visible via a live subagent-progress card (@nb/adr/0009): the function
    yields native ``ACTIVITY_*`` events inline with the pydantic-ai stream, and the adapter forwards
    them. Rows flip pending → in_progress → completed/failed as each subagent runs; each reviewer's
    findings ride along as the row's ``detail`` for the reader to expand. Usage still accumulates
    from the ``AgentRunResultEvent`` yielded per sub-run (@nb/adr/0008).
    """
    # The buyer's product query (with any priorities expressed in prose) is the newest user message.
    product = user_input

    # Show the planner working before anything streams, so the timeline isn't blank during research.
    progress = rb2.SubagentProgress()
    progress.add("planner", "Planning review sources", status="in_progress")
    yield progress.snapshot()

    # Planner run — yield its result event so its usage is counted (kept off the text timeline).
    plan_result = await planner_agent.run(_planner_prompt(product))
    yield AgentRunResultEvent(result=plan_result)

    # dict.fromkeys dedupes while preserving order — the planner (an LLM) may repeat a source type,
    # which would otherwise add a duplicate card row that never resolves and drop a reviewer's result.
    source_types = list(dict.fromkeys(plan_result.output.source_types))
    # The planner also pulls the buyer's stated priorities out of the free-text message (there is no
    # separate --priorities field in chat as there is in the CLI); thread them through so the reviewers
    # look for them and the synthesizer answers each directly.
    priorities = plan_result.output.priorities
    chosen = ", ".join(_SOURCE_LABELS.get(st, st) for st in source_types) or "no usable sources"
    planner_summary = f"Researching: {chosen}"
    if priorities:
        planner_summary += f" · priorities: {', '.join(priorities)}"
    progress.set("planner", "completed", summary=planner_summary)
    # Reveal a row per source type — all start concurrently below, so all show as in_progress.
    for st in source_types:
        progress.add(st, _SOURCE_LABELS.get(st, st), status="in_progress", summary="searching…")
    yield progress.snapshot()

    # Reviewer fan-out — one non-streamed run per source type, concurrently. As each finishes, flip
    # its row and attach its findings; a failed source is marked failed at once (the synthesizer
    # notes the gap). Rows flip in completion order, but the findings are keyed by source type so the
    # rendered output can be rebuilt in planner order below.
    findings_by_type: dict[str, SourceFindings] = {}
    tasks = [asyncio.ensure_future(_research(st, product, priorities)) for st in source_types]
    for coro in asyncio.as_completed(tasks):
        source_type, result = await coro
        if result is None:
            yield progress.mark(source_type, "failed", summary="no results")
            continue
        findings = result.output
        yield AgentRunResultEvent(result=result)
        findings_by_type[source_type] = findings
        n = len(findings.sources)
        yield progress.mark(
            source_type,
            "completed",
            summary=f"{n} source{'' if n == 1 else 's'} · {len(findings.recurring_praise)} pros, "
            f"{len(findings.recurring_complaints)} cons",
            detail={
                "praise": findings.recurring_praise,
                "complaints": findings.recurring_complaints,
                "sources": findings.sources,
            },
        )

    # Rebuild in planner order (source_types) so the "What each source said" section and the synth
    # prompt match the CLI's gather-order output — chat and CLI never disagree (@nb/adr/0009).
    findings_by_source = [findings_by_type[st] for st in source_types if st in findings_by_type]

    # Synthesizer runs last: its history is the memory the conversation continues from (threaded back
    # in as agent_history on the next turn — @nb/adr/0008). It has output_type=Synthesis, so its
    # answer is structured; streaming it raw would surface a `final_result` tool call showing JSON.
    synth_result = await synthesizer_agent.run(
        _synth_prompt(product, findings_by_source, priorities), message_history=agent_history
    )
    yield AgentRunResultEvent(result=synth_result)

    # Render the *same* structured verdict the CLI produces to Markdown and emit it as the visible
    # answer (@nb/adr/0009). One structured synthesis, rendered — chat and CLI never disagree.
    summary = build_summary(product, findings_by_source, synth_result.output)
    for event in rb2.text_message(render_markdown(summary)):
        yield event


app.set_welcome(
    title="Should I buy it?",
    message="Name a product — I research expert, customer, and forum reviews and give you an "
    "attributed pros/cons summary and a verdict, not just a star average.",
)
app.set_conversation_starters(
    [
        "Should I buy the Sony WH-1000XM6?",
        "Is the Ninja Creami worth it for someone who cares about ease of cleaning?",
        "Compare the reviews on the Framework Laptop 13 for long-term reliability",
    ]
)
app.set_themes(["deepsense", "deepsense-dark", "default"], default="ragbits")


if __name__ == "__main__":
    app.run()
