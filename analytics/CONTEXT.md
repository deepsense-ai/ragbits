# Analytics

The launcher-only read model and the labelling vocabulary it exists to count: annotations written
in the turn transaction, and the facts, pulse and spend read back from the record — in the project's
own process, or by its host for the console (ADR 0127). Implementation in
`extensions/rb2-analytics`; also speaks for the shared calculation in `core/rb2-db/analytics`,
the launcher's `analytics_layout.rs` and the console's analytics page.

## Language

### Labels

**Annotation**:
A content-free label attached to a conversation at write time, always a value from a closed set,
so it survives a retention purge and never quotes the user.
_Avoid_: tag, metadata (the column it lives in today), classification (the act)

**Dimension**:
One closed label set — topic, language, sensitivity — with its classifier, renderer, phase and
taxonomy version. Either **declared**, in an app's own code, or **configured**, by an operator in
the console; a declared dimension wins a name clash with a configured one.
_Avoid_: `Annotator` (the code name), category, taxonomy (bare)

**Configured dimension**:
A dimension an operator declared in the console rather than an app in code: a closed label set and
a prompt an LLM classifies with, held by the launcher per agent and pulled by every instance
([ADR 0078](../docs.old/adr/0078-annotation-dimensions-are-configured-in-the-launcher-and-pulled-by-instances.md)).
_Avoid_: annotator config, taxonomy editor, dynamic dimension

**Label**:
One value from a dimension's set; a dimension may carry several at once.
_Avoid_: tag, value, class

**Classifier**:
The callable a dimension runs over a turn's text to pick its labels; out-of-set results are
dropped before anything is stored.
_Avoid_: model (bare), annotator, labeller

**Classification**:
Computing a turn's annotations — *before* the reply, so the labels may shape it, or *after* it,
over the whole conversation; best-effort, never failing the turn.
_Avoid_: annotation (the result), tagging, inference

**Role**:
A label's relationship to its dimension on a fact row — `main`, `additional`, or `seen_only` (held
at some earlier turn, no longer, and not precisely datable). Identity's *role* is a different
word.
_Avoid_: primary/secondary (the code says `main`/`additional`), permission, user role

### Facts

**Fact**:
One row of the read model at one of its grains — a **conversation fact** (tokens, spend, latency,
turns, each dimension's main label), a **turn fact** (messages, duration, usage, cost), a
**subagent fact** or a **sub-agent run fact**; every measure on a row is additive at that grain and
nowhere else.
_Avoid_: metric, record, event

**Subagent fact**:
One row per distinct sub-agent active in a turn — `{agent, subagent, at}`, no usage on it — taken
from a *subagent card*'s rows, from a tool display that names a parent call (ADR 0174), and from a
declared *sub-agent run*'s start, nested runs included (ADR 0246); `subagent` is the label people
see, else the declared name. Says that a sub-agent worked in the turn, not how many times or how it
ended.
_Avoid_: subagent run (that is the core's one execution), delegation

**Sub-agent run fact**:
One row per declared *sub-agent run* (Conversation's word), nested runs included at their `depth`:
`{run_id, subagent, depth, outcome, failed, cancelled, duration_ms, started_at, at}`. `subagent` is
spelled as on the subagent fact; `outcome` is `completed`, `failed` or `cancelled` (the turn ended
first); `duration_ms` comes from the run's own lifecycle timestamps and is `null` without them
(ADR 0251). The grain failure rate and latency per sub-agent are read at.
_Avoid_: subagent fact (the per-turn one, which carries no outcome), run (bare), invocation

**Scan**:
One full, index-free read of an agent's database across every tenant that produces the fact
tables and a summary computed over the whole scan; bounded by a deadline and a row cap.
_Avoid_: query, report, aggregation

**Analytics reader**:
One source of a scan's conversation records — the project's own process or its host — answering
under the same calculation rules, which live once in `core/rb2-db/analytics`.
_Avoid_: analytics port, second implementation

**Pulse**:
A small rollup of one scan for the console's agent card — totals, a last-hour usage series,
latest activity — folded from the same scan the facts come from.
_Avoid_: health, stats, summary (the scan's own block)

**Panel**:
One viewer on the analytics page — a pivot, a chart — with its own pivots, filters and sort;
the announcement in feature config that says a panel exists is also called the panel.
_Avoid_: widget (Channels' word), chart (one kind of panel), report

**Dashboard layout**:
The arrangement of panels an operator saved for one agent — personal per subject, plus one
shared fallback — stored by the launcher as console state.
_Avoid_: dashboard (bare), view, workspace

### Datasets

**Dataset**:
An application's own table on the Analytics page, declared in code by a namespaced id
(`shop.orders`), a version, typed columns with optional roles and accepted filters, domain
metrics, default panels and limits, and answered by its provider
([feature page](../docs.old/how-to/analytics/show_your_own_datasets.md)).
_Avoid_: business table, custom table, report

**Provided dataset**:
A dataset another extension contributes, declared under `rb2.analytics.datasets` by that
extension's own id: only ids in its own namespace (`experiments.assignments`), discovered after the
application's, and served only while that extension is enabled (ADR 0270). The entry point is a
*provider* in the integration-kind sense; each dataset still has its own dataset provider.
_Avoid_: plugin dataset, extension dataset, dataset provider (that is the callable)

**Dataset descriptor**:
The serializable, versioned description of a dataset the console renders: data only, never the
provider, and discovered only through a launcher-signed call.
_Avoid_: schema (bare), dataset config, manifest

**Dataset provider**:
The in-process callable answering a validated dataset query with rows, metrics and explicit
truncation and completeness; its failure is reported as a failure, never as empty data.
_Avoid_: data source (bare), executor, connector

**Analytics source**:
One contributor of tables, default panels and a status clause to the console's Analytics page:
the native facts, the configured datasets, or the historical/channel **compatibility source**
kept for saved `business_*` panels.
_Avoid_: plugin, provider (the dataset's word), backend

**Quality dataset**:
One of the four provided datasets the Insights area presents — `evaluations.scores`,
`evaluations.batch_scores`, `feedback.conversation_ratings`, `simulations.runs` — whose columns and
population metrics are frozen by `ragbits.insights.v1` (ADR 0287). A missing measurement is null, an
error is an error row, never a zero.
_Avoid_: quality table, KPI dataset, score table

**Insights layout**:
The dashboard an application ships for its Insights area — `analytics(insights=InsightsLayout(...))`,
naming default panels in order (`"evaluations.scores/pass-rate"`). It is the *shipped* fallback
under an operator's personal and project layouts, never a replacement for them (ADR 0287).
_Avoid_: preset (bare), default dashboard, template

**Readiness**:
What a module reports about itself to the console — `ready`, `no_data` or `unconfigured`, with
checks and a next action — beside the describe answer it already serves. `disabled`,
`unauthorized` and `unavailable` are the shell's judgements, never a module's (ADR 0287).
_Avoid_: health, setup state, status (bare)

**Dormant panel**:
A saved panel whose table did not load this time: not drawn, and stored back with the layout.
_Avoid_: broken panel, orphan panel

### Money

**Spend**:
The cost in USD of a conversation's or turn's priced model calls, summed from the `cost_usd`
each call was stamped with when written; `None`, never zero, when nothing could be priced.
_Avoid_: cost (bare), billing, usage (Conversation's tokens)

**Billable call**:
A model call stamped with a cost when written — from a price row for its model at its time, or
failing that from the cost its framework reported — so it contributes to spend; an unpriced
call is counted beside spend, never priced at zero, until `reprice` visits it.
_Avoid_: paid call, priced request

**Pricing**:
The per-model, dated price rows spend is computed from: a snapshot of LiteLLM's price map,
keyed by provider and bare model name, which both analytics readers share and an application
can override.
_Avoid_: rates, tariff, cost table

### Production evaluations

**Evaluation definition**:
A named selection of recorded production conversations and the metric checks an operator wants
to apply to them.
_Avoid_: simulation scenario, dataset (an application's analytics table)

**Evaluation metric**:
A versioned numeric measurement of one recorded conversation, optionally judged against inclusive
bounds to produce a pass or fail.
_Avoid_: fact (the analytics read model's row), classifier (which selects annotation labels)

**Evaluation run**:
One queued execution of an evaluation definition, keeping the definition it used, selection
coverage, progress and per-conversation scores.
_Avoid_: turn, simulation (which generates new conversation traffic)

**Online evaluation**:
An evaluation definition saved `online`: also applied to live conversations after each of their
turns, off the turn's path, keeping the latest score per conversation and definition and showing
them as the `evaluations.scores` dataset (ADR 0271).
_Avoid_: live run, continuous run, monitor

**Conversation rating**:
A conversation owner's optional whole-conversation score, an integer 0–5 where 0 is a rating and
no row is *unrated*; opt-in per application, separate from a message's thumbs, scrubbed rather than
deleted when its conversation is erased (ADR 0064, ADR 0287).
_Avoid_: stars (the widget), CSAT, conversation feedback (the thumbs)

**LLM judge**:
An evaluation metric built by `llm_judge(...)` that asks a server-configured model to score a
conversation against a rubric on a numeric scale; its model, credential, rubric, scale and version
are the application's, and a failed or invalid answer is an error, never a score (ADR 0287).
_Avoid_: grader, evaluator (bare), judge prompt (the rubric)

**Metric provider**:
A distribution that contributes evaluation metrics — an LLM judge written once — under
`rb2.evaluations.metrics`; an application's own metric with the same id wins (ADR 0271).
_Avoid_: judge plugin, scorer, metric extension

### Experiments

**Experiment**:
An operator's A/B test on one *base agent*: weighted *variants*, each a registered agent, and a
*segment*; while `running`, an enrolled user's new conversations with the base agent go to their
variant's agent (ADR 0269).
_Avoid_: A/B test (prose only), flag, rollout (a feature flag's word)

**Variant**:
One arm of an experiment: an id, the registered agent it pins conversations to, and a weight.
_Avoid_: arm, bucket, cohort, treatment/control (prose only)

**Segment**:
Who an experiment enrols: pinned members, listed users, roles and user properties, then a traffic
share.
_Avoid_: audience, cohort, targeting

**Assignment** (an experiment's):
The variant a user was drawn into, remembered per experiment so their later conversations land in
the same one. About a person; not Identity's role assignment.
_Avoid_: allocation, bucket, enrolment (that is whether they are in at all)

**Exposure**:
The record that an experiment pinned one conversation to a variant's agent; erased with the
conversation.
_Avoid_: impression, event, assignment (that is per user)
