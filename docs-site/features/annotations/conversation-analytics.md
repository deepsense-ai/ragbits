# Conversation analytics

`rb2-analytics` turns a project's stored history into four flat fact tables and serves them to a
drag-and-drop pivot dashboard the launcher hosts — label distributions, spend per label, tokens per
agent, and the gap between what a conversation is labelled now and what it was ever labelled.

It is a serve extension with **no tables, no turn hooks and no write-time work**. Every number is
derived from records core already writes, so installing it costs nothing until someone opens the
dashboard.

```bash
mise run analytics:dashboard    # seed, build, serve; dashboard at /ragbits/admin/analytics
mise run analytics:seed         # just the data, into a scratch database
```

## Natural grains

| Table | Grain | Carries |
| --- | --- | --- |
| `conversations` | one row per conversation | tokens, spend, latency, turns, and each dimension's primary label as `ann_<dimension>` |
| `turns` | one row per turn | messages, duration, reported usage, billable usage and cost |
| `annotations` | one row per `(conversation, dimension, label, role)` | multi-label detail, the sticky `seen` history, and the drift between them |
| `subagents` | one row per `(conversation, turn, sub-agent)` | sub-agent activity |

Spend lives at its two natural additive grains: once per turn and folded once per conversation. It
never appears on `annotations` or `subagents`. A conversation with three annotation dimensions
produces three or more annotation rows, so putting `cost_usd` there would charge it repeatedly — and
a pivot UI would do exactly that the moment someone dragged the field into the wrong box. Separate
grains make the mistake impossible instead of documented.

What the split costs: the conversation table keeps only each dimension's *primary* label. That is
enough for "cost by topic", which is what the money is here to answer. Secondary labels and dropped
ones need one row per label.

The dashboard opens on `conversations`, grouped by the first annotation dimension with spend beside it.

## Where the annotation timestamp comes from

[Write-time annotations](write-time-annotations.md) are stored as a nested map on the conversation
row — `metadata.annotations.<dimension>` → `{main, additional, seen, version, turn_index}`. That
record has **no timestamp**, so on its face there is no time axis to chart against.

The way out is that the time already exists elsewhere. `core/turns` is keyed
`(tenant, conversation_id, turn_index, sub)` and its value carries `created_at`, and every annotation
record stamps the `turn_index` that wrote it. Joining the two recovers an annotation's time — for data
already on disk, without touching the annotation write path or the `AnnotationStore` contract.

A turn index can carry several rows (`sub` exists because the pre-pivot schema never constrained one
row per turn), so the turn's start is the **earliest** of them.

## What it cannot tell you

**History is gone.** Each turn overwrites the dimension's `main`/`additional`; only the sticky `seen`
union grows. So the last classification of each dimension survives and the rest does not, and no
read-side work can recover it. An append-only fact table on the write path is the only thing that would
stop the ongoing loss.

**Dropped labels have no date.** A label appearing only in `seen` was written by some earlier turn that
has been overwritten, so its time is unknowable. Those rows carry the dimension's last-write time with
`time_exact=0` and are counted in `inexact_time_facts`, rather than blended in silently.

## Three rules the numbers keep

**A rate is two numbers.** `latency_ms_total` and `latency_samples` ship separately, never as a mean.
A pivot engine sums columns, so the correctly weighted average is `SUM(total) / SUM(samples)` at
whatever grouping the user drags into place. A stored per-conversation mean could only be averaged
again — and an average of averages is wrong whenever the groups did different amounts of work, which is
the mistake the pre-pivot statistics extension made on this very measure.

**An unpriced call is not a free call.** `cost_usd` is `None` — not `0` — when nothing in a conversation
could be priced, matching how `SUM` treats NULL in `rb2.history.aggregate`, and `unpriced_calls` stays
beside it so the dashboard can say "$1.23 (+ 4 unpriced)". The seeder deliberately includes a model with no
price row so this case is visible in the demo.

**A conversation attribute is not summable.** On the annotation table `conv_turns`, `dim_label_count`
and `dim_seen_count` describe the conversation and repeat on every row it produces: filter and group by
them, never sum them.

## No time-window parameter, on purpose

A window is where a rollup API quietly goes wrong. Filter conversations by their start date and turns by
their activity date and the two numbers in one payload answer different questions — so any coverage rate
built on them is nonsense, and it looks entirely plausible. A pivot UI already filters on a real
timestamp column, correctly, in the browser. Handing it every row removes the whole class of mistake
rather than documenting it.

## Cost and bounds

Every request is a **full project scan across all tenants** — four scans with a msgpack decode per row, and no
index, because the labels are opaque bytes inside a value field. @nb/adr/0025 is explicit that new access
patterns pay for their own index tables, and none exists yet.

So the scan merge-reads the keyspaces in bounded chunks. A 10-second deadline and client
disconnect are checked between chunks and rows; `limit` (default 10 000, max 100 000) caps total rows
retained across the four response tables. Only whole conversations are retained, so their detail
remains complete, while the streaming summary continues over the project. A stopped scan reports its
reason and `summary.complete: false`; a capped payload reports `truncated: true` in the dashboard.

The `summary` block is computed over the **whole completed scan**, independently of the response cap.
That is why it exists server-side at all: a coverage rate derived in the browser from truncated rows
would describe a sample as though it were the population. A deadline-stopped summary is explicitly
partial and omits the population denominator.

## Access

`GET /api/analytics/facts` is launcher-only and intentionally covers every tenant in one project. It
answers only a call the launcher signed for this instance, carrying the `analytics` scope — the
project verifies it against `RAGBITS_LAUNCHER_PUBLIC_KEY`, so nothing about where the call came from
grants access. The console therefore reads it through the launcher's own
`/ragbits/api/agents/<name>/analytics/facts`, which authenticates the operator first; the project's
public proxy path refuses an unsigned call. `RAGBITS_LAUNCHER=1` still decides whether the extension
announces the dashboard, which is a display choice, not an access one.

## The dashboard

The extension ships **no UI**. It contributes the data and the `features.analytics` announcement; the
dashboard is the **Analytics page of the operator console** (`frontend/apps/admin`), served by the
**Rust launcher** at `/ragbits/admin/analytics` (the old `/ragbits/analytics/` URL redirects there).

That split is deliberate. Analytics is an operator surface — opened beside the console's project
list, not from inside a conversation — so it is not a chat plugin.

The page reads data through the launcher's own route (`/ragbits/api/agents/<project>/analytics/facts`)
and discovers what it can chart from the launcher's registry: any project announcing
`features.analytics.panel` appears in its project picker. So installing the extension in a project is
what makes the project show up — there is nothing to configure in the dashboard.

**Analytics is per project, not per agent**, and the distinction matters because this repo overloads
the word:

| Level | What it is | How you slice by it |
| --- | --- | --- |
| **project** | one launcher entry — one directory, one port, one process, **one database file** | the picker; one at a time |
| **agent** | a name a project registers inside itself, stored as `conversations.sdk` | the `agent` column; group and filter freely |

A scan therefore covers a project's *whole* database — every agent it registers — and `agent` is a
dimension in the result rather than a scope. Two projects cannot be read by one query: redb allows one
process per database file, so no single scan reaches both. A combined view would have to fan out and
merge client-side, and only additive measures could be summed there — a distinct conversation count and
a coverage rate could not. (The launcher's API still calls its entries "agents" — @nb/task/0066.)

```bash
mise run analytics:dashboard    # seed, build, serve, and print the URL
```

The default layout has nine panels: a full conversation pivot grid, spend by label, spend per day, a label crosstab, average
turn duration by agent, reported versus billed tokens, label distribution split by role, sub-agent
activity, and the busiest conversations. Every panel carries its own config sidebar, so any of them
can be re-pivoted or switched to another chart type in place, plus a
`group by` / `split by` picker in its header — Perspective's own slots are drop targets, which is
opaque until someone tells you to drag.

GridStack makes those viewers a dashboard: drag a header to move a panel, drag its corner to resize,
remove panels in place, or add a fresh datagrid from any of the four fact tables. Exploring is
throwaway by default: a reload rebuilds the shipped panels. **`save as default`** stores the panel
list, position, size and every viewer's plugin, pivots, filters, sort and expressions; `reset` restores
the nine shipped panels. That lives in `localStorage`, so it is one person's view in one browser, keyed per project:
a shared team default would need a table, a write path and an answer to whose default wins, which is a
different feature. A saved layout naming a column the data no longer has falls back to the shipped
panel rather than breaking it.

**Important:** `save as default` does not change the dashboard for other users. It saves only in the
current browser. A shared default for everyone requires backend persistence and authorization.

### Shared defaults and remote deployment

A shared default should be one layout document per project, read by every authorized dashboard user
and writable only by an operator. The smallest interface is a `GET`/`PUT` pair under the launcher's
`/ragbits/api/analytics/layout/{project}` namespace; the existing versioned layout JSON can remain the
stored value, so Perspective and GridStack details stay in the frontend.

The Rust launcher (`crates/ragbits/src/server.rs`) is the natural HTTP seam, but it is currently a local
development surface: it binds to `127.0.0.1`, has no authentication, and stores no dashboard state.
Exposing it on GCP therefore requires an authorization decision before enabling the write route.
For a single launcher instance, the layout may live in embedded redb on a persistent volume. Multiple
replicas require shared storage such as Cloud SQL or Firestore; a local file cannot provide one
consistent default across replicas. This persistence changes presentation only — access to the
cross-tenant facts remains governed separately by @nb/adr/0027.

[Perspective](https://perspective-dev.github.io/) provides the engine and viewer: Apache-2.0,
WebAssembly, a drag-and-drop Custom Element.

Three things worth knowing before touching the frontend:

- **Pinned to `@finos/perspective` 3.8.0, which is deprecated.** Perspective moved scope and continues
  as `@perspective-dev/*` at 5.x under the same maintainers. This app was built on 5.1.0 first, and on
  that line the chart plugins do not render — a chart's WebGL canvases stay at their default 300×150 and
  never resize, and `viewer.resize()` never resolves. 3.8.0 draws the same charts through SVG. The
  upgrade is blocked on that regression rather than on this repo.
- **`perspective-workspace` is not used.** Its dock of linked panels with a global-filter sidebar was
  tried first; at its only published version against a 5.1.0 engine the layout built and tables bound,
  but panels never painted and `flush()`/`resize()` never resolved. GridStack manages the independent
  viewer elements instead: movable and resizable panels, without the workspace's master filter.
- **A chart's `restore()` never settles**, even when the chart draws correctly, so it is started rather
  than awaited. Awaiting it stalls every later panel, and a timeout added to survive that reports
  visibly-correct charts as failed.

`build.target: 'esnext'` is required and sufficient — verified against upstream's own Vite example. No
WASM plugin, and no COOP/COEP headers.

## After changing the analytics contract

The launcher serves a built, hashed JavaScript bundle, while each supervised project imports the
Python extension once at process start. After changing either side, rebuild the dashboard and restart
the launcher and its projects. Then reload the page so the open tab loads the new bundle. A new
dashboard receiving an older project payload reports that the project needs a restart instead of
failing while constructing a Perspective table.
