# rb2-analytics

Project analytics as a serve extension: six flat fact tables over records core already writes,
launcher-only routes that serve them (`GET /api/analytics/facts`, the `GET /api/analytics/pulse`
rollup, `POST /api/analytics/query` and the dataset routes below), and a drag-and-drop pivot
dashboard the launcher serves. **Per project** — a scan covers a project's whole database, every
agent it registers included.

The distribution ships one extension, `analytics`. Write-time annotation is a distribution of its
own, [`rb2-annotations`](../rb2-annotations/README.md)
([ADR 0260](../../docs/adr/0260-five-integration-kinds.md)); this one still depends on it for one
release so that installing `rb2-analytics` keeps it. The `annotations(...)` factory is
`rb2.annotations.serve.annotations`, and nothing here exports it.

```bash
python -m rb2.analytics --db /tmp/analytics.redb seed --conversations 400 --days 45
```

## Natural grains, because one table cannot carry every measure honestly

| Table | Grain | Carries |
| --- | --- | --- |
| `conversations` | one row per conversation | tokens, spend, latency, turns, and each dimension's primary label as `ann_<dimension>` |
| `turns` | one row per turn | messages, duration, reported usage, billable usage and cost (every call of the turn, product calls included); `provider`/`model` from the agent's own calls only |
| `annotations` | one row per `(conversation, dimension, label, role)` | multi-label detail, the sticky `seen` history, and the drift between them |
| `subagents` | one row per `(conversation, turn, sub-agent)` | sub-agent activity without multiplying turn usage |
| `subagent_runs` | one row per declared sub-agent run, nested runs included | its `outcome` (`completed`, `failed`, `cancelled`), `failed`/`cancelled` as 0/1, `duration_ms` from the run's own lifecycle timestamps, `depth` |
| `spend` | one row per `(conversation, turn, purpose)` | billed calls, tokens and cost split by what each model call was for — `answer` for the agent's own run, `compaction`, or a product-defined purpose such as `title` |

Spend lives at its natural additive grains: once per turn, split once per `(turn, purpose)`, and
folded once per conversation. It never appears on `annotations` or `subagents`. A conversation with three annotation dimensions
produces three or more annotation rows, so putting `cost_usd` there would charge it repeatedly — and
a pivot UI would happily do exactly that when someone dragged the field into the wrong box. Splitting
the grains is what makes the mistake impossible rather than documented.

The cost of the split: the conversation table keeps only each dimension's *primary* label. That is
enough for "cost by topic", which is what the money is here to answer. Secondary labels and dropped
ones need one row per label.

## Where the annotation timestamp comes from

Annotations are stored as a nested map on the conversation row —
`metadata.annotations.<dimension>` → `{main, additional, seen, version, turn_index}`. That record has
**no timestamp**, so on its face there is no time axis.

The way out is that the time already exists elsewhere. `core/turns` is keyed by `turn_index` and
carries `created_at`, and every annotation record stamps the turn that wrote it. Joining the two
recovers the time — for data already on disk, without touching the annotation write path or the
`AnnotationStore` contract.

**History is still gone.** Each turn overwrites the dimension's `main`/`additional`; only the sticky
`seen` union grows. So the last classification survives and the rest does not, and no read-side work
can undo that. A label that appears only in `seen` was written by some turn we can no longer identify,
so it carries the dimension's last-write time with `time_exact=0` and is counted in
`inexact_time_facts` rather than blended in silently.

## Three rules the numbers keep

**A rate is two numbers.** `latency_ms_total` and `latency_samples` ship separately, never as a mean.
A pivot engine sums columns, so the correctly weighted average is `SUM(total) / SUM(samples)` at
whatever grouping the user drags into place. A stored per-conversation mean could only be averaged
again — and an average of averages is wrong whenever the groups did different amounts of work, which
is the mistake the pre-pivot statistics extension made on this exact measure.

**An unpriced call is not a free call.** `cost_usd` is `None` — not `0` — when nothing in a
conversation could be priced, matching `SUM`'s treatment of NULL in `rb2.history.aggregate`, and
`unpriced_calls` stays beside it so a panel can say "$1.23 (+ 4 unpriced)".

**A distinct count is not additive, and a conversation attribute is not summable.** On the annotation
table `conv_turns`, `dim_label_count` and `dim_seen_count` are attributes *of the conversation*,
repeated per row: filter and group by them, never sum them.

## Shared calculation

Both readers use `ragbits-analytics-core`, shipped through the existing `rb2-db` wheel
(`rb2.db.analytics`): this extension's scan in the project's own process, and the project host's
console reads (`rb2.host.console_reads`), which is what the console is answered from
([ADR 0127](../../docs.old/adr/0127-the-host-owns-persistence-and-a-conversation-session-scopes-the-runtime.md)).
The launcher keeps no aggregate copy of its own any more; it takes only the shared row limits from
the crate. Neither reader prices a call: spend is the `cost_usd` the store
stamped on each `llm_calls` row when it was written, from the registry (seed plus the application's
`register_pricing`) in force at that instant, so the two readers sum the same figure by construction.
See [ADR 0077](../../docs.old/adr/0077-analytics-calculations-are-shared-rust.md) and
[ADR 0124](../../docs.old/adr/0124-a-model-call-is-priced-once-at-write-time.md).

## Cost and bounds

Every request is a **full project scan** across all tenants — four scans with a msgpack decode per row, and no
index, because the labels are opaque bytes inside a value field. [ADR 0014](../../docs.old/adr/0014-storage-is-an-embedded-redb-file-per-agent-server.md) is explicit that new access
patterns pay for their own index tables, and none exists yet.

So the scan merge-reads the keyspaces in bounded chunks. A 10-second deadline and client
disconnect are checked between chunks and rows; `limit` (default 10 000, at most 100 000) caps total rows retained
across the six response tables. Only whole conversations are retained, so their detail remains
complete, while the streaming summary continues over the project. A stopped scan reports its reason
and `summary.complete: false`; a capped payload reports `truncated: true` in the panel header.

## Access

The endpoint is an operator surface: it covers every tenant in the project and answers only a call the
launcher signed for this instance, scoped to analytics (`rb2.serve.launcher`). It used to answer any
call from a local peer, which measured the launcher's proxy connection rather than the browser behind
it. The same module computes turn, conversation and project measures, so there is no second statistics
endpoint with another interpretation of cost or tokens.

## The dashboard

This extension ships **no UI**. It contributes the data and the `features.analytics` announcement; the
dashboard is the Analytics page of the operator console, `launcher/console`, served by the Rust
launcher at **`/admin/analytics`** (the old `/ragbits/analytics/` URL redirects there).

That split is deliberate. Analytics is an operator surface — you open it beside the launcher's
dashboard, not from inside a conversation — so it is not a chat plugin. It also needs a pivot engine
and a page of its own, which the launcher's hand-written admin HTML has no build step for.

It reads its data through the launcher's own route (`/api/agents/<name>/analytics/facts`), which
authenticates the operator and asks the project's host under the launcher's signature
(`/api/host/analytics/facts`, ADR 0127) — it does not relay to this extension's `/api/analytics/*`
routes — and discovers what it can chart from the launcher's registry: a project announcing `features.analytics.panel` gets the dashboard. Install
this extension in a project and its launcher shows it — no configuration.

**The unit is a project, not an agent.** This repo overloads the word, and the two levels behave
differently:

| Level | What it is | How you slice by it |
| --- | --- | --- |
| **project** | what one launcher runs — one directory, one port, one process, **one database file** | not at all: a dashboard is one project's |
| **agent** | a name a project registers inside itself (`app.agents()`, stored as `conversations.sdk`) | the `agent` column; group and filter freely |

So the scan covers a project's *whole* database — every agent it registers — and `agent` is a dimension
within the result. Two projects are two launchers with two database files, so no scan reaches both.
(The launcher's own API still calls the project "agents" in its routes.)

```bash
mise run analytics:dashboard    # seed, build, serve, and print the URL
```

The default twelve panels — spend by purpose and sub-agent failure rate and latency among them — are only a starting point. GridStack makes them movable and resizable; a
panel can be removed, and `Add panel` creates a fresh Perspective datagrid from any fact table or
dataset the load brought. The **Layout** menu stores the list, geometry and viewer configs on the
launcher ([ADR 0035](../../docs.old/adr/0035-analytics-dashboard-layouts-are-launcher-state.md)):
`save as mine` keeps one layout per operator, `save for the project` publishes the starting point
for every operator without one of their own, and `reset mine` / `reset the project's` delete them,
falling back to the project's layout and then the shipped one. The writes go to the launcher's
`/api/analytics/layouts/...` routes and need its `admin:analytics:layouts:write` permission. None
of this adds a write path to the project or to this extension.

A layout an earlier console saved in browser `localStorage` is still read, as a legacy copy, and is
removed when a personal layout is saved. Layout authorization does not replace the separate
cross-tenant analytics access boundary in
[ADR 0022](../../docs.old/adr/0022-analytics-is-one-cross-tenant-read-model-launcher-only.md).

The demo seeds rows under `trip_concierge`, the agent the project it serves
(`examples/trip_concierge`) registers. It gives the launcher the seeded file as `[storage] path`
through a scratch `RAGBITS_CONFIG`, because the launcher hands its project the record store its own
configuration names. A custom scratch setup can repeat `--agent NAME` to seed every agent name the
target project registers. Names outside that registry are intentionally filtered from this
extension's own `/api/analytics/facts` and `/api/analytics/pulse` responses.

After changing the response contract, restart the launcher and its supervised projects as well as
rebuilding the frontend. Running Python processes keep the extension version they imported at boot;
the dashboard detects an older payload and asks for that restart instead of passing missing tables to
Perspective.

Notes for whoever touches the frontend next:

- **Built on `@perspective-dev/*` at `^5.5.1`** (`client`, `server`, `viewer`, `viewer-charts` and
  `viewer-datagrid` in `launcher/console/package.json`). The earlier pin to the deprecated
  `@finos/perspective` 3.8.0 is gone.
- **`perspective-workspace` is not used.** Its dock of linked panels with a global-filter sidebar is the
  obvious fit and was tried; at its only published version against a 5.1.0 engine the layout built and
  tables bound, but panels never painted and `flush()`/`resize()` never resolved. GridStack manages
  independent `<perspective-viewer>` elements instead — movable and resizable, with no master filter,
  while every panel keeps its own config sidebar.
- **A chart's `restore()` never settles**, even when the chart draws correctly. It is started, not
  awaited; awaiting it stalls every later panel, and a timeout added to survive that reports
  visibly-correct charts as failed.
- `build.target: 'esnext'` is required and sufficient — verified against upstream's own Vite example.
  No WASM plugin, and **no COOP/COEP headers**.

## Application datasets

An application adds its own tables with `app.use(analytics(datasets=[...]))`: typed descriptors
plus in-process providers, served through two launcher-signed operations
(`GET /api/analytics/datasets`, `POST /api/analytics/datasets/{id}/query`) and rendered by the same
console page; `layout_import=` adds a third, `GET /api/analytics/datasets/imports`. `native=False`
serves only the datasets. See
[Application analytics datasets](../../docs.old/how-to/analytics/show_your_own_datasets.md) and
[`examples/analytics_datasets`](../../examples/analytics_datasets/README.md).

## Insights

Discovery is served whenever the feature is on, even with no dataset, because it also answers the
module's Insights readiness block — `insights: {contract, state, summary, checks, next_action}`,
one check per quality dataset being served
([`contract/insights/v1.md`](../../contract/insights/v1.md) §4, ADR 0287). Analytics reports
`ready`, or `unconfigured` when it serves neither the native read model nor a dataset; it never
scans to decide.

An application sets the shipped Insights layout with
`analytics(insights=InsightsLayout(panels=[...], rest=True, title="..."))`: the default panels a
fresh dashboard opens with, in order — a native panel by its id (`annotation-label-distribution`),
a dataset's default panel as `"<dataset>/<panel>"` (`evaluations.scores/pass-rate`). A named panel
whose dataset is not served this time is not drawn; `rest=False` leaves the unnamed defaults out.
Operators' personal and project layouts still win over it.

The console page shows a summary of the quality signals above the panels — online and batch
evaluations, annotations, conversation ratings and, apart, simulations — from each provider's
population metrics, telling a provider that failed from a dataset that is not offered and saying
when a read was truncated or stopped. Its agent and period filters reach a dataset through its
provider where the column accepts the filter, over the returned rows where it only has the
column, and are marked unsupported where it has neither. The drill-in address
`/admin/analytics?dataset=…&filter=[column,op,value]…` opens one transient, unsaved panel on top of
the saved layout, applying each filter server-side when the dataset accepts it, as a pivot filter
otherwise, and naming any it could not apply.

## Public calculation inputs

The Python fact functions accept timezone-naive datetimes as UTC and return timezone-aware
facts (`+00:00`). Aware inputs retain their offsets and microsecond precision. This includes
`facts_for_conversation()` turn-time callbacks and `conversation_fact()` inputs containing
caller-built `TurnFact` dates. Model-call pricing keeps its stricter contract: a naive call
timestamp remains unpriced, and `resolve_price()` requires an aware datetime.

Annotation calculations ignore non-string labels and unrelated renderer values. Unsupported
items in `seen` still count toward `dim_seen_count`; removing them would change the recorded
size of the sticky history. Versions retain Python's `str(value or "")` conversion.
