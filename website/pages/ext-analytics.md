---
title: analytics
head_title: analytics · ragbits v2 extensions
eyebrow: Extension
lede: Tables of conversations, turns, tokens, spend and annotation labels, read from the records the server already keeps and shown as pivot panels in the console.
meta:
  - Package <code>rb2-analytics</code>
  - Shows up in the console
---

## Use case {#use-case}

**What came in this month, and what it cost.** Every Monday Acme's support lead asks the same question: how many conversations, on which topics, at what spend.
{: .uc }

Acme Helpdesk is the support agent every extension page uses as its example. With analytics installed, the console's Analytics page answers that question from the conversations already recorded. Nothing extra is written per turn, and there is no reporting pipeline to build.

## Set it up {#set-it-up}

```bash
uv add rb2-analytics
```

Analytics works as soon as it is installed and needs no configuration: it adds no tables and no step to the turn. Listing it in `app.configure([...])` states that the app runs it.

```python title="server.py"
from rb2.analytics import analytics

app.configure([analytics()])
```

The dashboard is a page of the console, which the launcher serves at `/admin/analytics`. Run the app behind the launcher to see it. A server started on its own announces no panel, because there is no console to draw it in.

Topics come from [annotations](ext-annotations.html). Each dimension Acme declares there becomes a column on the conversations table, `ann_topic` and `ann_sensitive`, which is what lets the lead group spend by topic.

A new app has little to chart. To try the page with a month of data, write synthetic conversations into a scratch database file, then start the app with `RAGBITS_DB_PATH` set to that file. `--agent` is the name the app registers its agent under. Rows for any other name are left out of the app's analytics.

```bash
uv run python -m rb2.analytics --db /tmp/analytics.redb seed --conversations 400 --days 30 --agent helpdesk
```

To put your own tables next to the built-in ones, pass datasets. A **dataset** is a table your application describes in code: a namespaced id, typed columns, and a provider, the function that returns its rows.

```python title="server.py"
from rb2.analytics import Column, Dataset, DatasetContext, DatasetQuery, DatasetResult, analytics


def tickets(query: DatasetQuery, context: DatasetContext) -> DatasetResult:
    rows = [row for row in load_tickets() if query.matches(row)]
    return DatasetResult(rows=rows[: query.limit], truncated=len(rows) > query.limit)


TICKETS = Dataset(
    id="acme.tickets",
    title="Escalated tickets",
    columns=[
        Column("opened_at", "datetime", title="Opened", role="time", filters=("gte", "lt")),
        Column("queue", "string", title="Queue", role="category", filters=("eq", "in")),
        Column("minutes_to_close", "integer", title="Minutes to close", role="value"),
    ],
    provider=tickets,
)

analytics(datasets=[TICKETS])
```

## What people see {#what-people-see}

<figure class="shot pair"><a href="assets/tour/console-overview.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/console-overview.webp" width="1600" height="950" loading="lazy" alt="The console overview: 429 conversations, 2.2k turns, 5.7M tokens and $5.38 spend, a last-hour chart and deployment details."></a><a href="assets/tour/analytics-console.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/analytics-console.webp" width="1600" height="950" loading="lazy" alt="The Analytics page: a pivot table of conversations grouped by language with cost, tokens, turns and tool calls, and more panels below."></a><figcaption>The overview's totals come from analytics. On the Analytics page, drag a column into <i>Group by</i> or <i>Where</i> to re-cut a panel.</figcaption></figure>

- **Console overview:** the totals for conversations, turns, tokens and spend, and the last-hour chart. Without the extension the overview says to install it.
- **Console → <i>Analytics</i>:** a grid of panels, each a pivot table or a chart over one of the tables. An operator moves and resizes them, adds a panel, and saves the arrangement as their own layout.
- **Ask analytics:** a box on the same page that turns a question into a new panel. It needs `rb2-analytics[agent]` and uses the model named by `PYDANTIC_AI_MODEL`.
- **In the chat:** nothing. This is an operator's page.

## Options {#options}

| Option | Default | What it does |
| --- | --- | --- |
| `datasets` | `()` | Your application's own datasets. They are checked when the app is built, and a bad definition fails startup naming itself. |
| `native` | `True` | `False` drops the built-in conversation tables and the overview totals, for an app whose analytics are only its datasets. |
| `providers` | `True` | Also show the datasets other installed extensions declare under the `rb2.analytics.datasets` entry point, such as `evaluations.scores`. Each is served only while its extension is enabled. |

The seeding command takes these flags after `seed`. `--db`, the path of the scratch file, is required and goes before it.

| Flag | Default | What it does |
| --- | --- | --- |
| `--conversations` | 400 | How many conversations to write. |
| `--days` | 45 | How far back they are spread. |
| `--agent` | three sample names | An agent name to write rows for. Repeat it for several. |
| `--tenant` | `demo-tenant` | The tenant the rows belong to. |
| `--seed` | 20260805 | The random seed. The same seed writes the same rows. |

## How it works {#how-it-works}

- **Storage.** None of its own. Every number is worked out on request from records the server writes anyway: conversations, turns, model calls, events and annotation labels.
- **Six tables.** `conversations`, `turns`, `annotations` (one row per label a conversation holds), `subagents`, `subagent_runs` and `spend` (one row per turn and purpose, such as the answer or a title). Money sits only where it can be summed without counting a conversation twice: on turns, on spend and on conversations, never on the annotation rows.
- **Spend.** The price in USD stamped on each model call when it was written. A call that could not be priced is counted beside spend, never added as zero.
- **One scan per request.** A request reads the app's whole database, every tenant and every agent it registers. The scan stops after 10 seconds and returns at most 10,000 rows unless the caller asks for more, up to 100,000. A stopped or capped answer says so, and the totals describe the whole scan, not the rows returned.
- **Routes.** `GET /api/analytics/facts` returns the tables, `GET /api/analytics/pulse` the overview totals, `POST /api/analytics/query` the generated panel, and `/api/analytics/datasets` your datasets. They ignore who the end user is and cover all tenants, so they answer only calls the launcher signed. The console reads the tables and totals through the app's host process, which runs the same calculation.
- **Layouts.** A dashboard layout is saved by the launcher, one per operator plus one shared layout, not in the app's database.
- **Retention and erasure.** A retention purge deletes a conversation's content and keeps its row, its turn and model-call records and its labels, so the conversation still counts. Analytics keeps no data of its own, so it has nothing to erase.
- **What an operator can switch.** The console page is guarded by `admin:analytics:read`, `admin:analytics:query` and `admin:analytics:layouts:write`. `RAGBITS_DISABLE_EXTENSIONS=analytics` removes the routes and the page at deploy.

## Related {#related}

- [Analytics datasets](analytics-datasets.html): the full guide to showing your own data here.
- [annotations](ext-annotations.html): the labels analytics counts and groups spend by.
- [evaluations](ext-evaluations.html): scores of live conversations appear here as the `evaluations.scores` dataset.
- [otel](ext-otel.html): one trace per turn, for when you need a single turn rather than the totals.
- [Evaluation](evaluation.html): how annotations, evaluations and simulations fit together.
- [Configure in one place](extensions.html#configure-in-one-place): feature flags and what an operator can switch.
- Source: [`extensions/rb2-analytics`](https://github.com/deepsense-ai/ragbits/tree/main/extensions/rb2-analytics), used in [`examples/extension_tour`](https://github.com/deepsense-ai/ragbits/tree/main/examples/extension_tour). Datasets are shown in [`examples/analytics_datasets`](https://github.com/deepsense-ai/ragbits/tree/main/examples/analytics_datasets).

<div class="next" data-ext-next></div>
