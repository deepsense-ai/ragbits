---
name: ragbits-evaluation
description: Measure a ragbits v2 (package rb2) agent — production evaluations over recorded conversations with built-in and custom metrics (including an LLM judge) via rb2.evaluations, simulated users run against test targets via rb2.simulations, and write-time conversation labels via rb2.annotations that evaluations can filter on. Use when adding a metric or judge, scoring conversations, writing a regression scenario, testing an agent with a simulated user, classifying turns by topic or sensitivity, or explaining the console's Evaluations and Simulations pages.
---

# Evaluate an agent

ragbits v2 has three tools for quality, and they combine:

| Tool | Answers | Runs on | Package |
| --- | --- | --- | --- |
| **Annotations** | What is each conversation about? (closed label sets per turn) | every live turn, at write time | `rb2-annotations` |
| **Evaluations** | How good were real conversations? (scores and pass/fail per conversation) | recorded production conversations, when an operator queues a run | `rb2-evaluations` |
| **Simulations** | Does the agent finish these tasks? (scripted or LLM users against a target) | a test or staging target, never real users | `rb2-simulations` |

Typical loop: annotate turns by `topic` → evaluate the `topic=billing` slice with your judge →
reproduce failures as a simulation scenario → fix → rerun both. (Python packages use the working
name `ragbits`.)

## Evaluations

Installed, `rb2-evaluations` adds the console's **Evaluations** page with three built-in metrics.
Nothing runs until an operator saves a definition and queues a run.

Built-in metrics: `message_count`, `tool_call_count`, `assistant_contains` (case-insensitive, 0 or 1).
Each check has optional inclusive `minimum`/`maximum`; with no bounds the score is a measurement,
not a pass/fail check.

### Register your own metric or LLM judge

```python
from rb2.evaluations import Conversation, Metric, evaluations


async def resolved(conversation: Conversation) -> float:
    """1.0 when the last assistant message confirms a resolution."""
    replies = [m.text for m in conversation.messages if m.role == "assistant"]
    return 1.0 if replies and "resolved" in replies[-1].lower() else 0.0


async def helpfulness(conversation: Conversation) -> float:
    transcript = "\n".join(f"{m.role}: {m.text}" for m in conversation.messages)
    result = await judge_agent.run(f"Rate helpfulness 0-1. Reply with a number only.\n\n{transcript}")
    return float(result.output)


app.configure(
    [
        evaluations(
            Metric("resolved", "Resolved", resolved, version="1"),
            Metric("helpfulness", "Helpfulness (LLM judge)", helpfulness, version="2"),
            concurrency=2,
            max_queued=20,
            metric_timeout=60,
        )
    ]
)
```

- `Metric(id, title, measure, version="1")`; `measure` is `async (Conversation) -> float` and must
  return a finite number. Bump `version` whenever the metric's meaning changes (a judge prompt edit
  counts); each run stores the versions it used.
- `Conversation` has `tenant_id`, `conversation_id`, `messages` (`Message(role, text)`, visible user
  and assistant messages only) and `tools` (names called). Never SDK memory or credentials.
- A metric that raises gives an explicit per-metric error, never a zero. A timed-out metric ends the
  run with an error. Metrics must cooperate with `asyncio` cancellation.
- The judge is your application's: its own model and credentials, configured in your code.

### What the operator does

1. Console → **Evaluations** → **New evaluation**; name it.
2. Filters (ANDed): annotation labels (`topic=billing, refund` = either label), user id or user
   properties (`hd="example.com"`), agent id, tools called (all required), min/max messages, sample
   percent with a seed, conversation cap (max 1,000).
3. Metric checks with optional bounds (for `assistant_contains` set minimum `1` to require a match).
4. **Save definition**, then **Queue run**; open the run for coverage and per-conversation scores.

Limits: a scan reads at most 10,000 conversations or 20 seconds; each transcript at most 20,000 events
and one million characters; 100 definitions and the latest 100 terminal runs are kept; a full queue
returns 429. Queued runs survive restarts; interrupted runs end in error with partial scores.
Scores are erased with their conversation or tenant; no transcript or judge free text is stored.

Permissions: `admin:conversations:read` plus `admin:evaluations:read` (view), `:manage` (save
definitions), `:run` (queue and cancel).

## Simulations

A **simulated user** with a **persona** works through a **scenario**'s ordered **tasks** against a
**target** you register. After every reply a deterministic **check** decides whether the task is
done. Inert until configured; only registered targets can run.

```python
from rb2.simulations import (
    PydanticSimulatedUser,
    ScriptedSimulatedUser,
    SimulationTarget,
    TargetReply,
    TargetRequest,
    simulations,
)


async def respond(request: TargetRequest) -> TargetReply:
    session = request.state.setdefault("session", staging_agent.new_session(request.conversation_id))
    answer = await session.send(request.message)
    return TargetReply(
        text=answer.text,
        input_tokens=answer.usage.input_tokens,
        output_tokens=answer.usage.output_tokens,
        tool_calls=[call.name for call in answer.tool_calls],
    )


app.configure(
    [
        simulations(
            SimulationTarget(id="support-staging", title="Support agent (staging)", respond=respond),
            simulated_user=ScriptedSimulatedUser(),  # offline and deterministic
            max_concurrent=2,
            max_queued=8,
            callback_timeout=60.0,
            run_timeout=600.0,
        )
    ]
)
```

- Target ids match `[a-z0-9][a-z0-9_-]{0,63}`. Register test or staging targets with sandboxed tools,
  never production adapters with real credentials.
- `TargetRequest`: `run_id`, `conversation_id` (fresh per run), `turn_index`, `message`, `history`,
  `state` (a per-run dict; keep SDK sessions there). Callbacks are shared and must be safe to call
  concurrently. `respond` may return a plain `str`.
- Simulated users: `ScriptedSimulatedUser(follow_up="That did not answer it yet. Again: {goal}")`
  (no model), or `PydanticSimulatedUser(agent, instructions=..., max_history_turns=10,
  max_message_chars=2000)` over an injected `pydantic_ai.Agent` (install
  `rb2-simulations[pydantic-ai]`).
- The default checker `expected_substring` passes when the reply contains the task's `expected`
  text (casefolded, whitespace collapsed). It is literal, not a judge: a paraphrase fails. A custom
  `checker=` must be synchronous, fast, and return `bool`.
- Neither the target nor the simulated user ever sees `expected`; the target does not see persona or
  goal either.
- Runs: `queued → running → passed | failed | cancelled | error`. A timeout ends the run `error`; a
  straggling callback keeps its slot until it really stops.
- Runs live in the server's embedded database by default (`store=None`); pass a store to change it.
- Console access: the routes admit the launcher relay scopes `simulations-read` and `simulations-run`; seeded administrator roles include them, custom roles need the read and run grants added.

In the console: **Simulations** → pick a target → enter a persona and tasks (goal + expected) → set
a turn limit → run, and read each transcript with per-turn latency, tokens and tool calls.

## Annotations

Content-free labels per conversation, from **closed label sets**: a classifier can only pick from the
labels you declare, so stored annotations never leak conversation text. Inert until a dimension is
registered (in code, or by an operator in the console).

```python
from rb2.annotations import Annotator, TurnText
from rb2.annotations.serve import annotations


def classify_topic(text: TurnText) -> str | None:
    t = (text.conversation or text.user_text or "").lower()
    return "billing" if "invoice" in t or "refund" in t else "support"


app.configure(
    [
        annotations(
            topic=Annotator(labels=("billing", "support", "other"), classify=classify_topic, version="1"),
            sensitive=Annotator(labels=("sensitive", "other"), classify=classify_sensitive, phase="before"),
        )
    ]
)
```

- `Annotator(labels, classify, render=ranked_labels, version="1", mode="inline", phase="after")`.
  `classify` takes a `TurnText` (`user_text`, `assistant_text`, `conversation`) and returns a label,
  a list, or `None`; sync classifiers run in a worker thread, `async` ones on the loop.
- Out-of-set labels are dropped before anything is stored. Use `single_label` as `render` for a
  one-label dimension.
- `phase="after"` (default) classifies the whole conversation after commit, off the reply's latency
  path. `phase="before"` classifies the user's message before the agent answers; its labels reach the
  model as a context block and agent code reads them with `rb2.annotations.serve.before_labels()`.
- Bump `version` when the taxonomy's meaning changes, including a rewritten classifier prompt.
- `mode="deferred"` is declared intent only; such annotators are skipped with a warning.
- Labels feed the console's analytics and the evaluation filters.

## Checklist

- [ ] Metrics are `async`, return finite floats, have a `version`, and cancel cleanly.
- [ ] The LLM judge uses the app's own model config; no transcript text is persisted by your metric.
- [ ] Simulation targets are staging/test, with per-run state in `request.state`.
- [ ] Every task has a literal `expected` string the checker can find.
- [ ] Annotation dimensions are closed sets with a version; `before` only where the reply should use it.
