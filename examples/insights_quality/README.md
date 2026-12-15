# Insights quality

One support agent with the whole Insights workflow configured by the application: analytics with a
shipped layout, two closed-label annotation dimensions, a deterministic metric and an LLM judge,
optional 0–5 conversation stars, and a registered simulation target. The agent and the judge are
scripted, so it runs offline with no API key and answers the same way every time.

```bash
mise run dev insights_quality     # chat at http://localhost:8000/, console at /admin/
```

Sign in on the developer page with the role `admin` to see every console page.

## Run with a local password account

From the repository root, run `examples/insights_quality/serve.sh` to build and start the launcher
with password sign-in only. Open `http://127.0.0.1:8320/` for chat or `http://127.0.0.1:8320/admin/`
for the console. Set `PORT` to change the loopback port.

On first launch the script creates an owner account. It defaults to `admin@ragbits.local` and
saves a generated password in `examples/insights_quality/.ragbits/password`. Set `INSIGHTS_USER`
and `INSIGHTS_PASSWORD` before first launch to supply your own credentials.

## What is configured where

Everything below is the application's, in [`server.py`](server.py) (`app.configure([...])`). The
console shows it read-only and never stores a copy.

| Extension | Configured as |
| --- | --- |
| `analytics` | `analytics(datasets=[ILLUSTRATIVE], insights=InsightsLayout(title="Support quality", panels=[...]))` |
| `annotations` | `topic` (`refunds`, `billing`, `account_access`, `other`) and `outcome` (`answered`, `deflected`) |
| `evaluations` | `states_policy` (deterministic, 0–1) and `llm_judge.helpfulness` (1–5, version `helpfulness@1`) |
| `feedback` | `feedback(conversation_rating=True)`: owner-only 0–5 stars beside the message thumbs |
| `simulations` | `support-staging`, an isolated test target answering like the agent |

What an operator creates in the console — evaluation definitions and runs, configured dimensions,
dashboard layouts, simulation scenarios and runs — starts empty. The one exception is the table
`insights_demo.sample_week`, titled **"Illustrative sample — not real traffic"**: seven fixed, made-up
days so a fresh dashboard is not blank. Every row says `illustrative=true`; start the server with
`INSIGHTS_ILLUSTRATIVE=0` to leave it out.

## Walkthrough

1. **Console → Analytics.** The *Insights setup* panel lists each feature's state. Evaluations is
   *unconfigured* until a definition is saved.
2. **Console → Evaluations.** Create a definition, mark it online, and add *States the refund
   policy* (minimum `1`) and *Helpfulness judge* (minimum `4`).
3. **Chat.** Ask *"I'd like a refund for my kettle"*, *"Where do I find my invoice?"* and *"Tell me a
   joke"* in three conversations. Rate the first 5 stars and the second 0 (a 0 is a rating, not
   "unrated"); leave the third unrated.
4. **Console → Analytics.** Pass rate and mean score per metric (the latest snapshot of each
   conversation), the rating distribution with rated and unrated counts, and the `topic` labels. The
   joke scores 2 with the judge and fails its check; the two metrics' scales are never averaged
   together.
5. **Drill in.** From *Annotation dimensions*, open a label in Analytics; from a row naming a
   conversation, open the conversation (needs *conversations: read*).
6. **Batch.** Run the definition from Evaluations: its results are the separate
   `evaluations.batch_scores` dataset, never mixed with the online scores.
7. **Errors are not zeros.** Ask *"gibberish refund"*: the offline judge answers out of scale, and
   the score is recorded as an error with no value.
8. **Simulations.** Start a run on `support-staging` with the task *Ask for a refund*, expecting
   `30 days`. It appears in `simulations.runs` as simulated traffic and adds no production
   conversation.

## A live judge

With a model configured on the server the judge is real; the key stays in the server's environment
and never reaches the console:

```bash
INSIGHTS_JUDGE_MODEL=openai:gpt-4.1-mini OPENAI_API_KEY=... mise run dev insights_quality
```

A one-call smoke test of the judge wiring on its own:

```bash
RAGBITS_JUDGE_SMOKE_MODEL=openai:gpt-4.1-mini OPENAI_API_KEY=... uv run pytest tests/test_evaluations_judge.py -k smoke
```

## Tested

`tests/test_insights_example.py` drives this file through its public routes: conversation →
annotation → online and batch evaluation → rating → Analytics, a simulation as a separate population,
a judge error, erasure (scores removed, a scrubbed rating kept and linking nowhere), restricted
callers, and `feedback` switched off and back on.

The scripted agent has no tools, so `server.py` sets `RAGBITS_SCREENING_FAILURE_POLICY=fail_open`
explicitly, as `examples/desktop_signin` does; an agent with tools uses Ragbits ToolSpecs instead.
