# Newsletter research pipeline (Pydantic AI)

A scheduled multi-agent research assistant that would, every week: monitor sources
(arXiv/HF/blogs) → dedupe against everything previously covered → score relevance against a
persistent interest profile → deep-read the top candidates with a subagent that fetches full
papers → draft the issue → deliver it (Slack/email).

Four Pydantic AI agents, orchestrated in plain Python:

- **`monitor_agent`** — scans sources (via the `search_sources` DuckDuckGo tool) for recent,
  notable work → a list of candidates.
- **`scorer_agent`** — scores each candidate against the reader's interest profile, keeping what
  clears the relevance bar.
- **`deep_read_agent`** — the subagent: fetches a paper's full text (`fetch_paper` tool) and
  distills a faithful summary, key points, and why it matters.
- **`writer_agent`** — drafts the issue from the deep reads, in the profile's house style.

This example is as much an **executable spec** as a demo. The research pipeline is real and runs
end to end, but the four things a production version needs *from the framework* do not exist yet —
so the example stubs them and prints a loud banner (never a silent fake) each time it falls back.
See **[Framework gaps](#framework-gaps)** below.

## Run it

```bash
mise r examples:newsletter-research
```

Starts the AG-UI server (`server.py`) and the chat frontend together, then opens
http://localhost:5173. Give it your interests (comma-separated) and watch the issue draft stream in.

Needs `OPENAI_API_KEY` (or `PYDANTIC_AI_MODEL=anthropic:...` + `ANTHROPIC_API_KEY`). No database
service: history persists to an embedded database file created on first run. A repo-root `.env` is picked up automatically.

## `agent.py`

The standalone pipeline, runnable on its own — not wired into the `ragbits` workspace. Carries its
own [PEP 723](https://peps.python.org/pep-0723/) inline dependency block, so `uv run` executes it
directly with no prior `uv sync`:

```bash
uv run examples/newsletter_research/agent.py "LLM agents, evals, retrieval-augmented generation"
```

Runs one weekly pass and prints the drafted issue as Markdown. The interest list can be passed as
CLI args; otherwise it prompts. Model defaults to `openai:gpt-4o-mini`; override with
`PYDANTIC_AI_MODEL`. Framework-gap fallbacks are announced on stderr as they happen.

## `server.py`

The same pipeline served through the `ragbits` AG-UI stack — this one *does* use the workspace
(run `uv sync` first — no database service needed; the server creates its embedded database file on first run):

```bash
uv run examples/newsletter_research/server.py   # AG-UI server on http://127.0.0.1:8100
cd frontend && npm run dev:chat                 # ragbits chat UI on http://localhost:5173
```

It registers the agent with `@app.agent`: the research stages run as sub-runs, then the writer's
native Pydantic AI event stream is yielded for the frontend to render — the same multi-run-turn
shape the `product_review` example used. A served turn is triggered by an HTTP message; there is no
scheduling (that's a gap — below).

## Framework gaps

`ragbits` is a serving + persistence + observability layer over third-party agent SDKs, not an
agent-authoring framework. The multi-agent orchestration above lives in the SDK, which is fine. But
this pipeline deliberately stresses four capabilities the framework does **not** have — each is
stubbed here (`profile.py`, `budget.py`, `evals.py`) and written up as a task to close it.

### Persistent typed interest profile + coverage ledger — [`@nb/task/0050`](../../noboard/tasks/0050-typed-cross-run-agent-profile-store.md)

The profile (topics, reader feedback, house style) and the coverage ledger (everything already
shipped, so a paper is never sent twice) are cross-run, cross-conversation state the agent reads and
writes under a schema. The framework's only agent state is **agent memory** — an opaque, per-
conversation blob, the opposite contract — plus an untyped `metadata JSONB` column. So
`ProfileStore` raises, and the pipeline falls back to an ephemeral in-memory profile that forgets
everything at process exit (which is exactly why dedupe never catches anything: the ledger is empty
every run).

### Scheduling + pipeline-grain idempotency / checkpointing — [`@nb/task/0051`](../../noboard/tasks/0051-scheduled-and-event-triggered-runs-with-pipeline-grain-idempotency-and-checkpointing.md)

There is no module for this at all — a run can only be triggered by an inbound HTTP request. The
intended design is a cron trigger ("every Monday 08:00") plus event triggers, with idempotency at
the pipeline grain so a crashed Monday run doesn't double-cover a paper the following week. The
framework has strong idempotency at the *turn* grain but nothing for a resumable multi-step pipeline.

### Evaluation harness (LLM-as-judge + golden dataset + regression) — [`@nb/task/0052`](../../noboard/tasks/0052-evaluation-harness-llm-as-judge-scoring-golden-datasets-and-model-prompt-regression.md)

The writer's summaries must stay faithful to their sources. `evals.py` sketches the intended
harness — `judge_summary(source, summary)` returning a typed verdict, and a `run_regression(model)`
gate over the golden set in `golden/issues.jsonl` — but both raise, because the framework ships no
eval surface. Its tests are ordinary pytest over the persistence/serve layers.

### Enforced per-run token/cost budget + graceful degradation — [`@nb/task/0053`](../../noboard/tasks/0053-per-run-token-and-cost-budgets-enforced-at-the-orchestrator-with-graceful-degradation.md)

Deep-read fan-out scales with how many papers clear the bar, so cost is unbounded. `budget.py`
sketches a `RunBudget` the orchestrator would consult to degrade gracefully (budget low → fewer deep
reads, shorter issue) rather than overspend or hard-fail. The framework *measures* cost in detail
(`llm_calls`/`turns` tables, `v_cost` view, `report` CLI) but *enforces* nothing, so `deep_read_count`
raises and the pipeline falls back to a fixed cap.
