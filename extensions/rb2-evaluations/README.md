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
bounds is a measurement, not a pass/fail check. Register application metrics, including an
application-owned LLM judge, with an async callable returning a finite number:

```python
from rb2.evaluations import Metric, evaluations


async def helpfulness(conversation):
    # This is your application's judge, configured with its own model and credentials.
    return await judge.score(conversation.messages)


app.use(evaluations(Metric("helpfulness", "Helpfulness", helpfulness, version="1")))
```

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
metric, agent, user, conversation, time), and — with `rb2-experiments` — as `experiments.scores`,
split by experiment variant. They are erased with their conversation.

Metric exceptions produce explicit per-metric errors, never a zero score. A timed-out metric ends
the run with an error; its concurrency slot remains occupied until the callback stops. Callbacks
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
