---
title: Evaluation
eyebrow: Guide
lede: Because every turn is recorded, you can measure an agent on what really happened. Label turns as they are written, score recorded conversations with your own metrics, and rehearse with simulated users before a release.
---

## Three tools, one record

| Extension | Answers | Runs | Calls your agent? |
| --- | --- | --- | --- |
| [`annotations`](#label-turns-as-they-are-written) | What is this conversation about? Is it sensitive? | On every turn, inside the turn's transaction | No |
| [`evaluations`](#score-recorded-conversations) | How good were last week's billing conversations? | When an operator queues a run in the console | No, it reads the record |
| [`simulations`](#rehearse-with-simulated-users) | Does the staging build still complete these tasks? | When an operator starts a simulation | Yes, a test target you register |

Annotations feed the other two: evaluations filter by label, and the console's analytics count labels and spend per label.

## Label turns as they are written {#label-turns-as-they-are-written}

An annotation dimension is a **closed label set** and a classifier. Classifiers can only pick from the labels you declared, so stored annotations never leak conversation text.

```python title="server.py"
from rb2.annotations import Annotator, TurnText
from rb2.annotations.serve import annotations


def classify_topic(turn: TurnText) -> list[str]:
    text = (turn.conversation or turn.user_text or "").lower()
    labels = [
        label
        for label, words in {"billing": ("invoice", "refund", "charge"), "shipping": ("order", "delivery")}.items()
        if any(w in text for w in words)
    ]
    return labels or ["other"]


app.configure(
    [
        annotations(
            topic=Annotator(labels=("billing", "shipping", "other"), classify=classify_topic, version="1"),
            sensitive=Annotator(labels=("sensitive", "other"), classify=classify_sensitive, phase="before"),
        )
    ]
)
```

| Field | Meaning |
| --- | --- |
| `labels` | The closed set. Anything else a classifier returns is dropped before it is stored. |
| `classify` | <code>TurnText -&gt; label &#124; [labels] &#124; None</code>. A sync callable runs in a worker thread; an `async def` is awaited and cancelled if the client disconnects. A small LLM over the closed list is the intended production default. |
| `phase` | `"after"` (default) classifies the whole conversation after commit, off the latency path. `"before"` classifies the user's message before the agent answers, and the labels reach the model as a context block (`before_labels()` in agent code). |
| `version` | The taxonomy revision. Bump it when a dimension's meaning changes, including a rewritten classifier prompt. |

Operators can also declare dimensions from the console, as [Annotation dimensions](annotation-dimensions.html) describes. A dimension declared in code wins if both claim a name. With no dimension declared, the extension costs nothing per turn.

## Score recorded conversations {#score-recorded-conversations}

Install `rb2-evaluations` and the console gets an **Evaluations** page. Nothing runs until an operator queues a saved definition, and runs never start agent turns on real users.

### Register your own metrics

Built-in metrics are `message_count`, `tool_call_count` and `assistant_contains`. Add application metrics, including an LLM judge with its own model and credentials, as async callables that return a finite number:

```python title="server.py"
from pydantic import BaseModel, Field
from pydantic_ai import Agent
from rb2.evaluations import Conversation, Metric, evaluations


class Verdict(BaseModel):
    score: float = Field(ge=0, le=1)


judge = Agent(
    "openai:gpt-4o-mini",
    output_type=Verdict,
    instructions="Rate from 0 to 1 how fully the assistant resolved the user's request.",
)


async def helpfulness(conversation: Conversation) -> float:
    transcript = "\n".join(f"{m.role}: {m.text}" for m in conversation.messages)
    result = await judge.run(transcript)
    return result.output.score


async def used_order_lookup(conversation: Conversation) -> float:
    return 1.0 if "order_status" in conversation.tools else 0.0


app.configure(
    [
        evaluations(
            Metric("helpfulness", "Helpfulness (LLM judge)", helpfulness, version="1"),
            Metric("order_lookup", "Looked the order up", used_order_lookup, version="1"),
            concurrency=2,
            metric_timeout=60,
        )
    ]
)
```

A metric that raises records an explicit per-metric error, never a zero. Bump `version` when a metric's meaning changes; every run stores the definition and metric versions it used.

### Run an evaluation from the console

1. Open **Console → Evaluations**, choose **New evaluation** and name it.
2. Set filters: annotation labels (`topic=billing, refund`), user id or account properties, agent, tools called, message counts and a sample percentage. Filters combine with AND.
3. Choose a conversation cap and a sample seed. The same seed keeps the same sample.
4. Add metric checks with optional inclusive bounds. Without bounds a score is a measurement, not pass/fail. For a text check, set the minimum to `1` to require a match.
5. **Save definition**, then **Queue run**. Selection reads the committed record when the run starts.
6. Open the run in **Run history** for coverage, progress and per-conversation scores.

<div class="note"><span class="pet" data-pet="goggles"></span><div><p><b class="t">Limits worth knowing</b>A scan reads at most 10,000 conversations or 20 seconds, and samples at most 1,000. Queued runs survive a restart; an interrupted run ends in error and keeps its partial scores. Scores are erased with their conversation, and no transcript or judge text is stored.</p></div></div>

Access needs `admin:conversations:read` plus `admin:evaluations:read` to view, `:manage` to save definitions and `:run` to queue or cancel.

## Rehearse with simulated users {#rehearse-with-simulated-users}

A simulated user with a **persona** works through a **scenario**'s ordered tasks against a **target** you register. After every reply a deterministic check decides whether the current task is done. Register test or staging targets with sandboxed tools, never production.

```python title="server.py"
from rb2.simulations import ScriptedSimulatedUser, SimulationTarget, TargetReply, TargetRequest, simulations


async def respond(request: TargetRequest) -> TargetReply:
    # Keep any SDK session in request.state: it is fresh for every run.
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
            simulated_user=ScriptedSimulatedUser(),
        )
    ]
)
```

| Piece | Choices |
| --- | --- |
| Simulated user | `ScriptedSimulatedUser()` sends the goal, then a follow-up, with no model. `PydanticSimulatedUser(agent)` writes each message with an LLM from the persona, the goal and the recent transcript. |
| Check | `expected_substring` (default): the reply contains the task's expected text, case- and whitespace-insensitive. A custom `checker` must be synchronous and return a `bool`. |
| Limits | `max_concurrent` (1–8), `max_queued`, `callback_timeout`, `run_timeout`. A run is `passed`, `failed` (turn budget spent), `cancelled` or `error`. |

Neither the target nor the simulated user ever sees a task's expected text; only the checker does. Start runs from **Console → Simulations**; `examples/agent_simulation` has an offline fixture that runs with no model calls.

## A workflow that ties them together

1. Declare a `topic` annotation so every conversation is labelled as it is written.
2. Register a judge metric with `evaluations(Metric(...))`.
3. Each week, queue an evaluation filtered to `topic=billing` with `helpfulness ≥ 0.7` and read the failing conversations.
4. Turn the failures into simulation scenarios, and run them against staging before the next release.

The console's [Insights](insights.html) area shows all of it together, with LLM judges and optional conversation stars.

<div class="next">
  <a href="context-limits.html"><small>Previous</small>Context limits</a>
  <a class="fwd" href="insights.html"><small>Next</small>Insights →</a>
</div>
