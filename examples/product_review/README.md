# Product review agent

A Pydantic AI **multi-agent** "should I buy this?" aggregator. Given a product (and optionally what
the buyer cares about most), it researches reviews and returns an attributed, source-linked
pros/cons summary and a verdict — aggregating what reviewers said, not offering its own opinion.

Three agents, fanned out:

- **`planner_agent`** — picks which review *source types* fit this product category (expert /
  editorial, retailer / customer, community forums). The mix differs for a $20 gadget vs a $2,000
  appliance.
- **`reviewer_agent`** — run once per chosen source type, concurrently (`asyncio.gather`), each
  backed by **`web_search`** (DuckDuckGo via `ddgs`, no API key). Extracts recurring praise,
  recurring complaints, and long-term reliability signals, citing real URLs.
- **`synthesizer_agent`** — reconciles the (possibly contradictory) findings into overall
  pros/cons, a best-for / not-for verdict, and direct answers to the buyer's priorities.

## Run it

```bash
mise r examples:product-review
```

Starts the AG-UI server (`server.py`) and the chat frontend together, then opens
http://localhost:5173 to chat in the browser.

Needs `OPENAI_API_KEY` (or `PYDANTIC_AI_MODEL=anthropic:...` + `ANTHROPIC_API_KEY`). No database
service: history persists to an embedded database file created on first run. A repo-root `.env` is picked up
automatically if present.

## `agent.py`

The standalone aggregator, runnable on its own — not wired into the `ragbits` workspace or its
embedded-database-backed history store. Carries its own [PEP 723](https://peps.python.org/pep-0723/) inline
dependency block, so `uv run` executes it directly with no prior `uv sync`:

```bash
uv run examples/product_review/agent.py "Sony WH-1000XM6 headphones"
uv run examples/product_review/agent.py "Sony WH-1000XM6" --priorities "battery life,comfort"
```

One-shot: it plans source types, researches each in parallel (watch the `[plan]` /  `[web_search]`
traces), synthesizes, and prints a rendered Markdown report. The async `run_review_summary(product,
priorities)` entrypoint returns a validated `ProductReviewSummary`, and `render_markdown(summary)`
turns it into the report. Model defaults to `openai:gpt-4o-mini`; override with `PYDANTIC_AI_MODEL`.

## `server.py`

The same aggregator served through the `ragbits` AG-UI stack — this one *does* use the workspace
(run `uv sync` first — no database service needed; the server creates its embedded database file on first run):

```bash
uv run examples/product_review/server.py   # AG-UI server on http://127.0.0.1:8100
cd channels/web && npm run dev:chat            # ragbits chat UI on http://localhost:5173
```

One served turn spans **several** agent runs ([ADR 0008](../../docs/adr/0008-a-turn-may-span-several-runs.md)): the planner and each reviewer run
non-streamed and are yielded as `AgentRunResultEvent`s so their token usage is counted. The fan-out
is shown live as a **subagent-progress card** ([ADR 0009](../../docs/adr/0009-a-served-function-may-interleave-ag-ui-events.md)) — each subagent's status flips as it
runs, and a completed reviewer's row expands to its recurring praise / complaints / cited sources.
The **synthesizer runs last**; its structured verdict is rendered to Markdown (the same
`render_markdown` the CLI uses) and emitted as the answer ([ADR 0009](../../docs/adr/0009-a-served-function-may-interleave-ag-ui-events.md)), rather than streamed as a
raw `final_result` tool call. The `rb2-adapters-pydantic` adapter accumulates usage/`llm_calls`
across every run, so the whole turn's cost is recorded — not just the visible one.

> **One-shot, by design.** The conversation's persisted memory is the *synthesizer's* history only
> ([ADR 0008](../../docs/adr/0008-a-turn-may-span-several-runs.md)), and only the synthesizer sees it on the next turn — the planner and reviewers start
> fresh. So a follow-up message is treated as a **new product query** (it re-runs the whole pipeline)
> rather than continuing the prior research from a structured record. Good for a "name a product →
> get a summary" demo; continuation is one-shot by design.
