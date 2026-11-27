---
title: Your own analytics datasets
eyebrow: Guide
lede: Show your application's own data, such as tickets or orders, on the console's Analytics page. You describe a table and write the function that returns its rows. The console draws it without any change to the launcher or the page.
---

## Two ways to contribute a dataset

A **dataset** is a table described in code: a namespaced id, typed columns, and a **provider**, the function that returns its rows. The [analytics](ext-analytics.html) extension serves it and the Analytics page renders it beside the built-in tables.

<div class="cards">
  <div class="card"><span class="id">From the application</span><p>Pass your datasets to the factory in <code>server.py</code>: <code>analytics(datasets=[...])</code>.</p></div>
  <div class="card"><span class="id">From another extension</span><p>An extension package lists a function under the <code>rb2.analytics.datasets</code> entry-point group. Installing the package is enough. <code>rb2-experiments</code> and <code>rb2-evaluations</code> do this.</p></div>
</div>

## Declare a dataset

Acme Helpdesk keeps the tickets its agent escalated to a person. This puts them on the Analytics page with one default panel:

```python title="server.py"
from rb2.analytics import (
    Column,
    Dataset,
    DatasetContext,
    DatasetQuery,
    DatasetResult,
    DefaultPanel,
    Metric,
    TimeBucket,
    analytics,
)


def tickets(query: DatasetQuery, context: DatasetContext) -> DatasetResult:
    matched = []
    for ticket in load_tickets():  # your own data source
        if context.cancelled():
            return DatasetResult(
                rows=matched[: query.limit],
                truncated=len(matched) > query.limit,
                complete=False,
                stop_reason=context.stop_reason(),
            )
        if query.matches(ticket):
            matched.append(ticket)
    closed = [t["minutes_to_close"] for t in matched if t["minutes_to_close"] is not None]
    return DatasetResult(
        rows=matched[: query.limit],
        truncated=len(matched) > query.limit,
        total_rows=len(matched),
        metrics={
            "tickets": len(matched),
            "mean_minutes": sum(closed) / len(closed) if closed else None,
        },
    )


TICKETS = Dataset(
    id="acme.tickets",
    title="Escalated tickets",
    description="One row per ticket the helpdesk agent escalated to a person.",
    columns=[
        Column("ticket_id", "string", title="Ticket", role="identifier"),
        Column("opened_at", "datetime", title="Opened", role="time", filters=("gte", "lt")),
        Column("queue", "string", title="Queue", role="category", filters=("eq", "in")),
        Column("minutes_to_close", "integer", title="Minutes to close", role="value"),
    ],
    metrics=[
        Metric("tickets", "tickets"),
        Metric("mean_minutes", "mean minutes to close"),
    ],
    panels=[
        DefaultPanel(
            id="tickets-per-week",
            title="Tickets per week by queue",
            plugin="Y Bar",
            columns=("ticket_id",),
            group_by=("week",),
            split_by=("queue",),
            aggregates={"ticket_id": "count"},
            time_bucket=TimeBucket("opened_at", "W", name="week"),
            width=12,
        ),
    ],
    provider=tickets,
    default_limit=1000,
)

app.configure([analytics(datasets=[TICKETS])])
```

A definition is checked when the app is built. A bad one raises `DatasetDefinitionError`, naming the dataset and the problem, and the server does not start. What reaches the browser is the description only: ids, titles, column types, panels. The provider stays in your process.

### Dataset

| Field | Default | Rules |
| --- | --- | --- |
| `id` | required | Two or three lower-case segments joined by dots, such as `acme.tickets`. The dot keeps it apart from the built-in table names. Saved dashboard layouts store the id, so do not rename it. |
| `title`, `description` | required, `""` | Shown on the page. At most 160 and 2,000 characters. |
| `columns` | required | 1 to 128 `Column`s with unique names. |
| `provider` | required | A callable, plain or `async`. See [Write the provider](#write-the-provider). |
| `metrics` | `()` | Up to 32 `Metric`s the provider computes. |
| `panels` | `()` | Up to 32 `DefaultPanel`s a fresh dashboard opens with. |
| `default_limit`, `max_limit` | 10,000 and 100,000 | The rows of one read when the caller names no limit, and the most it may ask for. `1 ≤ default_limit ≤ max_limit ≤ 100,000`. |
| `deadline_seconds` | `10.0` | How long one read may take. At most 30. |
| `version` | `1` | A positive integer for your own schema changes. It is returned with every read. |

### Column

| Field | Rules |
| --- | --- |
| `name` | Letters, digits and underscores, at most 64 characters, not starting with a digit. |
| `type` | `string`, `integer`, `float`, `boolean` or `datetime`. |
| `title`, `description` | Optional. The title defaults to the name. |
| `role` | Optional, what the column means: `time` (must be a `datetime`), `value`, `category` or `identifier`. The pair `conversation_tenant` and `conversation_id`, both strings and declared together, lets a row link to its conversation in the console. |
| `filters` | The server-side filters your provider accepts on this column: `eq`, `in`, and `gte` and `lt` on `integer`, `float` and `datetime` columns. A filter you did not declare is refused before the provider runs. Finer slicing happens in the browser over the returned rows. |

### Metric, DefaultPanel and TimeBucket

| Type | Fields | Rules |
| --- | --- | --- |
| `Metric` | `id`, `title`, `format`, `description` | A total the provider computes and returns in `DatasetResult.metrics`. `format` is `number` (default), `currency_usd`, `percent` (a fraction, shown times 100) or `duration_ms`. |
| `DefaultPanel` | `id`, `title`, `plugin`, `columns`, `group_by`, `split_by`, `aggregates`, `sort`, `filter`, `time_bucket`, `width`, `height` | `plugin` is `Datagrid` (default), `Y Bar`, `X Bar`, `Y Line`, `Y Area`, `Y Scatter`, `X/Y Scatter`, `Treemap` or `Sunburst`. `aggregates` maps a column to `sum`, `count`, `avg`, `min`, `max`, `last` or `distinct count`. `sort` entries are <code>(column, "asc" &#124; "desc")</code>. `filter` entries are `(column, operator, value)` with `==`, `!=`, `>`, `>=`, `<`, `<=`, `contains`, `is null` or `is not null`. `width` is 1 to 12 (default 6) and `height` 3 to 24 (default 5). Every column a panel names must be declared. |
| `TimeBucket` | `column`, `unit`, `name` | Groups a `datetime` column by `m`, `h`, `D` (default), `W`, `M` or `Y`. The panel refers to the result as `name` (default `bucket`), which must not be an existing column. |

## Write the provider {#write-the-provider}

A provider takes `(query, context)` and returns a `DatasetResult`. A plain function runs in a worker thread. An `async def` is awaited.

| You receive | What it is |
| --- | --- |
| `query.limit` | The most rows to return, already checked against `max_limit`. |
| `query.filters` | The filters asked for, each with `column`, `op` and `value`, already checked against the columns' declarations and converted to the column's type. |
| `query.matches(row)` | Applies every filter to one row, for a provider that filters in memory. A missing or `None` value never matches. |
| `context.operator` | The console account that asked, as the launcher authenticated it, or `None`. |
| `context.db` | The project's database, for a provider over data the project already stores. |
| `context.cancelled()` | True once the caller has gone or the deadline has passed. Check it between chunks of work. |
| `context.stop_reason()` | `"cancelled"`, `"deadline"` or `None`. |

The context carries no tenant and no end user. A dataset read is an operator's read across the whole application, so narrow it yourself if your data needs that.

| You return | Default | Meaning |
| --- | --- | --- |
| `rows` | required | A sequence of mappings keyed by column name. A key you did not declare is an error. A declared column you leave out is `None`. |
| `truncated` | `False` | More rows matched than you returned. |
| `complete` | `True` | `False` when you stopped before seeing every row. Your metrics then describe only what you saw. |
| `total_rows` | `None` | How many rows matched, when you know. |
| `stop_reason` | `None` | Why you stopped early. Pass `context.stop_reason()`. |
| `metrics` | `{}` | A finite number or `None` for each declared metric id. |

Every answer is checked against the declaration. Each value must have its column's type, a `datetime` may be a `datetime`, a `date` or an ISO string and is read as UTC when it has no zone, and a string is at most 1,024 characters. If you return more rows than the limit, the answer is cut to the limit and marked truncated. A plain function cannot be interrupted, only told: a provider that never checks `context.cancelled()` keeps running after the caller has gone.

## Provide datasets from an extension

An extension that keeps data worth charting declares a function in its own package. The function takes no arguments and returns a list of `Dataset`s. The entry-point name is the extension's id:

```toml title="pyproject.toml"
[project.entry-points."rb2.analytics.datasets"]
experiments = "rb2.experiments.analytics:datasets"
```

- Every id starts with that name: `experiments.assignments`, not `assignments`.
- The datasets are discovered when the app is built and added after the application's own. `analytics(providers=False)` leaves them out.
- A dataset is listed and readable only while its extension is installed and switched on. This is checked on every request, so switching a feature flag needs no restart.
- A package whose function fails to load, or declares an invalid dataset, is logged and left out. If one of its ids is also declared by the application, the package's whole set is left out.
- Being listed does not mean the data behind it is ready. A provided dataset can still fail when read.

## Access control

The dataset routes on your server answer only calls the launcher signed. The console reaches them through the launcher, which checks the operator's permission first:

| Permission | Allows |
| --- | --- |
| `admin:analytics:read` | List the datasets and read their rows, with the built-in tables and saved layouts. |
| `admin:analytics:query` | The *Ask analytics* box, which spends the project's model budget. |
| `admin:analytics:layouts:write` | Save and delete dashboard layouts. |

To add a stricter rule of your own, raise `DatasetAccessDenied` in the provider. It can narrow access and never widen it:

```python
from rb2.analytics import DatasetAccessDenied


def tickets(query, context):
    if context.operator not in SUPPORT_LEADS:
        raise DatasetAccessDenied("ticket data is limited to support leads")
    ...
```

The app's public configuration says only that datasets exist. Their ids, columns and panels are answered to the launcher alone.

## Outcomes and error codes

A failed read is never shown as an empty table. Each outcome has its own answer:

| Outcome | Status | `error` | On the Analytics page |
| --- | --- | --- | --- |
| Rows, or none | 200 | &nbsp; | The panels, and a status line with the row count and metrics. **TRUNCATED** and **INCOMPLETE** are flagged there. |
| No such dataset, or its extension is switched off | 404 | `unknown_dataset` | *unknown dataset* beside the dataset's title. |
| A limit or filter the declaration does not allow | 422 | `invalid_query` | The reason, such as the filter the column does not accept. |
| The provider raised `DatasetAccessDenied` | 403 | `access_denied` | *access refused*, with your message. |
| The provider raised anything else | 502 | `provider_failed` | *provider failed*. The cause is in the server log, not in the answer. |
| The provider answered outside its declaration | 502 | `provider_contract` | *provider failed*, naming the row and column. |
| The provider ran past its deadline | 504 | `provider_timeout` | *provider timed out*. |

The launcher itself refuses a dataset id of the wrong shape or a query that is not a JSON object with 422, and a query body over 16 KiB with 413.

## Limits

| Limit | Value |
| --- | --- |
| Datasets per application, and per providing extension | 32 |
| Rows in one read | `default_limit` when unnamed, at most `max_limit`, never above 100,000 |
| Time for one read | `deadline_seconds`, at most 30, plus 2 seconds before the read is abandoned |
| Filters in one read | 16, and 100 values in one `in` filter |
| Columns, metrics, default panels per dataset | 128, 32, 32 |

A read is one snapshot: there is no paging and no streaming. Datasets are answered by a running instance, so a stopped project shows none.

## What is already there

With `native=True`, the default, the page also has six built-in tables read from the conversation record:

| Table | One row per |
| --- | --- |
| `conversations` | Conversation, with turns, tokens, spend and each annotation dimension's primary label as `ann_<name>`. |
| `turns` | Turn, with messages, duration, reported and billed tokens, and cost. |
| `annotations` | Label a conversation holds: conversation, dimension, label and role. |
| `subagents` | Sub-agent that was active in a turn. |
| `subagent_runs` | Sub-agent run, with its outcome and duration. |
| `spend` | Turn and purpose: model calls split by what each was for. |

Two shipped extensions provide datasets: `evaluations.scores` from [evaluations](ext-evaluations.html), and `experiments.assignments`, `experiments.conversations` and `experiments.scores` from [experiments](ext-experiments.html).

`analytics(datasets=[...], native=False)` drops the six tables and the console overview's totals, for an application whose analytics are only its own data.

## Read the numbers honestly

- **Compute totals in the provider.** A total worked out in the browser from a truncated table describes a sample as if it were everything. A metric is for the whole matching population, and the status line prints it beside the row count.
- **Say when you stopped.** Return `complete=False` with a `stop_reason` when a read ends early. The page then states that the totals cover only what was read.
- **A truncated table is a sample.** When more rows match than the limit, the page says so, with `total_rows` when you gave it. Sort before you cut, so the rows kept are the ones that matter, such as the newest.
- **Unknown is not zero.** Return `None` for a metric you cannot compute, such as a rate over no rows. The page shows it as unknown.
- **Sum only what adds up.** On the built-in `annotations` table a conversation has a row for each label, so its `conv_turns` repeats: filter and group by it, never sum it. Spend is kept off that table for the same reason and lives on `conversations`, `turns` and `spend`.
- **An unpriced call is not free.** On the built-in tables `cost_usd` is empty when nothing could be priced, and `unpriced_calls` sits beside it.
- **History is not kept per turn.** A conversation keeps the latest labels of each dimension and the set it ever held. Rows with the role `seen_only` carry an approximate time, marked `time_exact = 0`.
- **The data is the provider's.** The console draws what your function returns and cannot tell stale or partial source data from correct data.

## The worked example

[`examples/analytics_datasets`](https://github.com/deepsense-ai/ragbits/tree/main/examples/analytics_datasets) holds two small applications. `support_desk.py` keeps the built-in tables, uses an `async` provider and links rows to conversations. `shop_orders.py` serves only its dataset, with a plain provider and an access rule. Run one behind the launcher, as in [Run a project](operate.html), and open `/admin/analytics`.

<div class="next">
  <a href="annotation-dimensions.html"><small>Previous</small>Annotation dimensions</a>
  <a class="fwd" href="channels.html"><small>Next</small>Channels →</a>
</div>
