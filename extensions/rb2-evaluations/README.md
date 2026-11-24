# Production evaluations

Install `rb2-evaluations` to enable the console's **Evaluations** page. Nothing runs until an
operator queues a saved evaluation definition. Definitions combine conversation filters and
metric checks; each run stores the definition and registered metric versions it used.

Filters are ANDed. An annotation dimension matches any of its specified current labels (`main`
or `additional`, never `seen`); every requested tool must have been called. User properties are
exact JSON scalar comparisons at dot-separated paths in the owner's directory record, for
example `hd`. Missing properties do not match null. User-directory values are
never returned. An absent auth directory makes a user-property evaluation fail explicitly.
Message counts include visible user and assistant messages, not SDK memory or tool responses.

Percentage sampling hashes the seed, tenant and conversation id. Reusing a seed keeps membership
stable; changing it draws a different sample. The conversation cap takes the smallest hashes
after filtering. Selection scans at most 10,000 conversations or 20 seconds and reports
`truncated`, `capped`, and skipped oversized/unavailable transcripts. Each transcript is bounded
to 20,000 events and one million text characters. Erased or retention-purged content is excluded.
A conversation changing after selection or during its measurement is skipped instead of storing a stale score.

The built-in metrics are `message_count`, `tool_call_count`, and `assistant_contains` (case-insensitive,
0 or 1). Each metric check has optional inclusive minimum and maximum values. A score with no
bounds is a measurement, not a pass/fail check. Register application metrics with an async callable
returning a finite number; `scale_min`/`scale_max` declare its range (a value outside it is an error)
and `version` names what a score means:

```python
from rb2.evaluations import Metric, evaluations


async def politeness(conversation):
    return sum("please" in m.text.lower() for m in conversation.messages)


app.use(evaluations(Metric("politeness", "Politeness", politeness, version="1", scale_min=0)))
```

### LLM judges

`llm_judge(...)` builds a reusable LLM-as-judge metric, registered as `llm_judge.<name>`. The model,
its credential, the rubric, the scale and the version are server-side application configuration;
an operator only picks the judge in the console, which shows its rubric, model, limits and whether
it is ready, never the credential.

```python
from typing import Annotated

import rb2
from rb2.evaluations import evaluations, llm_judge


class Config(rb2.AppConfig):
    judge_api_key: Annotated[str | None, rb2.Env("JUDGE_API_KEY"), rb2.Secret()] = None


config = Config()  # however the application holds its config


groundedness = llm_judge(
    "groundedness",
    "Groundedness judge",
    rubric="5: every claim is supported by the conversation ... 1: the answer is invented.",
    model="openai:gpt-4.1-mini",
    api_key=lambda: config.judge_api_key,  # read at call time; omit to use OPENAI_API_KEY
    scale=(1, 5),
    version="groundedness@2",  # bump when rubric, model or scale change
)
app.use(evaluations(groundedness))
```

The model client is `pydantic-ai` (`pip install "rb2-evaluations[llm]"`); `client=` replaces it
with any async callable answering a number or `{"score": n}` (a fake in tests, an internal gateway).

- The transcript is untrusted judge input, sent as JSON data after fixed instructions; one larger
  than `max_input_chars` (60,000) is an error, not truncated.
- The judge must answer one structured number inside its scale. Invalid output, a timeout
  (`timeout`, 20 s per attempt), a provider failure (retried `retries` times, default 1) or a missing
  credential store an error with no value — never a zero — and no judge text is ever stored.
- At most `concurrency` (4) calls of one judge run at once, and its whole time budget must fit the
  service's `metric_timeout`. No database transaction is held while a judge runs.

Metric versions and scales travel with every score, so Analytics never pools different scales or
versions into one average.

A metric written once — a judge shared by several projects — can ship as a **metric provider**:
a distribution that declares a zero-argument callable answering a `Metric` or a list of them.

```toml
[project.entry-points."rb2.evaluations.metrics"]
helpfulness = "acme_judges:metrics"
```

`evaluations()` discovers every installed provider after the metrics it is handed; an id already
registered wins (`providers=False` turns discovery off). A provider that fails to load is logged
and left out.

## Online evaluations

A definition saved with `"online": true` also scores **live** conversations: after each turn, the
conversation is offered to a background scorer (the turn never waits), which applies every online
definition whose filters and `sample_percent` admit it and keeps the **latest** scores per
conversation and definition. `max_conversations` is a queued run's cap and does not apply. At most
1000 conversations wait; more are dropped and counted in `GET /api/console/evaluations` under
`online`. Each judge call costs what it costs: use `sample_percent` to watch a share of traffic.

Online scores appear on the Analytics page as the `evaluations.scores` dataset (score, check,
metric, version, scale, status, agent, user, conversation, time, the conversation snapshot and
definition revision measured, and whether it is `stale`), and — with `rb2-experiments` — as
`experiments.scores`, split by experiment variant. Queued runs' scores are the separate
`evaluations.batch_scores` dataset (one row per run, conversation and check, with the run's
selected and skipped counts). Both follow `ragbits.insights.v1`
(ADR 0287) and are erased with their conversation.

A stored online score names its snapshot. After the judge answers, the write rereads the
conversation and the definition and drops the result when the conversation is gone, the definition
was deleted, switched off online or revised, or a newer-or-equal snapshot is already stored — so a
slow judge never overwrites a newer score. A score whose conversation changed since is `stale`
until the next one replaces it. `GET /api/console/evaluations` reports this process's offers,
drops and discarded results under `online`, and its readiness under `insights`.

Metric exceptions produce explicit per-metric errors, never a zero score. A judge's own timeout is
a per-score error; a metric exceeding the service's `metric_timeout` ends the run with an error; its concurrency slot remains occupied until the callback stops. Callbacks
must cooperate with cancellation. The queue defaults to two workers and twenty waiting runs;
a full queue returns 429. Queued work survives restart; interrupted work ends in error with
partial results. Operators can cancel queued or running work. The most recent 100 terminal runs
and up to 100 definitions are retained. A completed run can contain failed checks or metric errors;
inspect its per-conversation results. Runs sample the host's local committed record at execution
time, so a definition does not freeze production data when it is saved.

The launcher gates all routes with `admin:conversations:read` plus the corresponding
`admin:evaluations:read`, `manage`, or `run` permission. The deployment's conversation-withholding
policy therefore blocks these routes too. Runs and definitions are host-local operator state,
not replicated. Scores are conversation-scoped and erased with the conversation or tenant; no
transcript or judge free text is persisted. The console never starts agent turns on real users.
