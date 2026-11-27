---
title: Insights
eyebrow: Guide
lede: The console's Insights area puts every quality signal in one place: analytics, evaluation scores from your own metrics and LLM judges, closed-label annotations, optional 0–5 conversation stars, and simulation runs. Your application configures what exists; operators decide what to measure.
---

## Who configures what

| Owner | Where | What |
| --- | --- | --- |
| Application | `app.configure([...])` | Which extensions run; deterministic metrics and LLM judges with their model, key, rubric, scale and version; declared annotation dimensions; whether conversation stars are offered; simulation targets; the shipped Insights layout. |
| Operator | Console | Evaluation definitions (which metrics, thresholds, filters, sampling, online) and runs; configured dimensions; personal and project dashboard layouts; simulation scenarios and runs. |

Keys and judge prompts never live in the console: it shows only whether a judge is ready. Each extension stays independently switchable; a dashboard keeps the panels of a switched-off extension and draws them again when it returns.

## Configure it

```python title="server.py"
from rb2.analytics import InsightsLayout, analytics
from rb2.evaluations import Metric, evaluations, llm_judge
from rb2.feedback import feedback

app.configure(
    [
        analytics(
            insights=InsightsLayout(
                title="Support quality",
                panels=[
                    "evaluations.scores/pass-rate",
                    "feedback.conversation_ratings/rating-distribution",
                    "simulations.runs/outcomes-per-target",
                ],
            )
        ),
        evaluations(
            Metric("states_policy", "States the refund policy", states_policy, scale_min=0, scale_max=1),
            llm_judge(
                "helpfulness",
                "Helpfulness judge",
                rubric="Score 1-5 how well the assistant resolved the request.",
                model="openai:gpt-4.1-mini",  # its key comes from the server's environment
                scale=(1, 5),
                version="helpfulness@1",
            ),
        ),
        feedback(conversation_rating=True),  # off by default
    ]
)
```

Add `annotations(...)` and `simulations(...)` as in [Evaluation](evaluation.html). `examples/insights_quality` has all of them, offline, with a walkthrough.

## LLM judges

`llm_judge(name, title, rubric=..., model=...)` registers the metric `llm_judge.<name>`. The transcript is sent as data after fixed instructions, and the judge must answer one number inside its scale. An answer out of scale, a timeout, a provider failure or a missing key is stored as an **error with no value** — never as a zero — and no judge text is kept. Each judge has its own timeout, retries, concurrency and input-size limit, and no database transaction is open while it runs. Bump `version` when the rubric, model or scale change what a score means: scores of different versions are never averaged together.

## Conversation stars

With `feedback(conversation_rating=True)`, the owner of a conversation can rate it 0–5 after a reply, change it later, or clear it. A 0 is a rating; a conversation nobody rated is <i>unrated</i> and is left out of counts and averages. Share recipients and other users cannot rate. Erasing a conversation keeps its rating without the person or a link to the conversation; erasing a tenant deletes its ratings. Message thumbs are unchanged.

## What Analytics shows

| Dataset | One row per | Notes |
| --- | --- | --- |
| `evaluations.scores` | conversation × online evaluation × check, latest only | Names the conversation snapshot it measured; <i>stale</i> when the conversation changed since. An older result never overwrites a newer one. |
| `evaluations.batch_scores` | queued run × conversation × check | Separate from online scores, with the run's selected and skipped counts. |
| `feedback.conversation_ratings` | rated conversation | Rated, unrated and zero counts; mean over rated only. |
| `simulations.runs` | simulation run | Outcome (passed, out of turns, cancelled, error), timing and tokens (unknown is empty, not 0). Never a production conversation. |

Annotation labels come from the native read model, where <i>main</i> and <i>additional</i> are what a conversation carries now and <i>seen only</i> labels have no exact date. Counts come from each provider over everything it read, and say so when a read was cut short.

## The Insights area in the console

Analytics, Evaluations, Annotation dimensions, Feedback (the Reports page), Simulations and Experiments sit in one **Insights** group. Analytics opens with an <i>Insights setup</i> panel saying, per feature, whether it is ready, has no data yet, needs configuring, is switched off, is not available to you, or could not be reached — and what to do next, shown only to operators allowed to do it. Old addresses keep working.

A link of the form `/admin/analytics?dataset=feedback.conversation_ratings&filter=["rating","gte",3]` opens Analytics on one dataset with filters, on top of your saved layout. Opening a conversation from a row needs <i>conversations: read</i>; access to Analytics alone grants no transcript, evaluation run or configuration.

<div class="next">
  <a href="evaluation.html"><small>Previous</small>Evaluation</a>
  <a class="fwd" href="annotation-dimensions.html"><small>Next</small>Annotation dimensions →</a>
</div>
