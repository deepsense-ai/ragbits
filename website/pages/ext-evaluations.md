---
title: evaluations
head_title: evaluations · ragbits v2 extensions
eyebrow: Extension
lede: Scores recorded production conversations with metrics you choose, in runs an operator queues from the console.
meta:
  - Package <code>rb2-evaluations</code>
  - Shows up in the console
---

## Use case {#use-case}

**Do refund answers cite the help centre?** Every Acme answer about refunds or an account should point to a help-centre article. The support lead wants to check that on a sample of real conversations, not on a test set.
{: .uc }

Acme Helpdesk is the support agent every extension page uses as its example. With evaluations on, the lead saves an **evaluation definition** in the console: which recorded conversations to select, and which checks to apply to each. Queuing it scores those conversations as they were recorded. No agent turn is started and no customer hears about it.

## Set it up {#set-it-up}

```bash
uv add rb2-evaluations
```

Evaluations works as soon as it is installed, with three built-in metrics: `message_count`, `tool_call_count` and `assistant_contains`, which is 1 when an assistant message contains a given text. Nothing is scored until an operator saves a definition.

An **evaluation metric** is one number measured on one recorded conversation. Write your own as an async function that takes the conversation and returns a number. This is also where a model that judges the answer goes.

```python title="server.py"
from rb2.evaluations import Conversation


async def cites_a_source(conversation: Conversation) -> float:
    """1 when an assistant answer names a help-centre source, else 0."""
    return float(any(m.role == "assistant" and "Source:" in m.text for m in conversation.messages))
```

Register it under an id and a title. Listing the extension in `app.configure([...])` replaces the installed default with one that also knows your metric.

```python title="server.py"
from rb2.evaluations import Metric, evaluations

app.configure([evaluations(Metric("cites_source", "Cites a help-centre source", cites_a_source, version="1"))])
```

The rest happens in the console. Under <i>Evaluations</i>, choose <i>New evaluation</i>, select conversations whose `topic` label is `refunds`, add the metric `cites_source` with a minimum score of 1, save, and press <i>Queue run</i>. The `topic` label comes from [annotations](ext-annotations.html).

## What people see {#what-people-see}

<figure class="shot"><a href="assets/tour/evaluations-run.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/evaluations-run.webp" width="1600" height="950" loading="lazy" alt="An evaluation run: conversations scanned and selected, and per-conversation scores for cites_source and tool_calls with Passed, Failed or Measured outcomes."></a><figcaption>Console → <i>Evaluations</i>: filter by annotation labels, tools, users or message counts, sample a percentage, and give each metric bounds. A score without bounds is a measurement.</figcaption></figure>

- **Console → <i>Evaluations</i>:** the saved definitions, the form that edits one, and the run history. A run shows how many conversations were scanned and selected, then each conversation's score and outcome per metric.
- **Console → <i>Analytics</i>:** scores of live conversations as the `evaluations.scores` table, when [analytics](ext-analytics.html) is installed and a definition has <i>Score live conversations</i> ticked.
- **In the chat:** nothing. End users never see a score.

## Options {#options}

| Option | Default | What it does |
| --- | --- | --- |
| `*metrics` | none | Your `Metric` objects. An id must be unique and must not reuse a built-in one. |
| `concurrency` | 2 | How many runs execute at once, from 1 to 8. |
| `max_queued` | 20 | How many runs may wait, from 1 to 100. Queuing into a full queue is refused with status 429. |
| `metric_timeout` | 60 | Seconds one metric may take on one conversation. A metric that times out ends a queued run with an error. |
| `providers` | `True` | Also load metrics from installed **metric providers**: packages that declare metrics under the `rb2.evaluations.metrics` entry point, so one judge can serve several apps. Your own metric wins an id clash. |

A metric is described by the fields of `Metric`:

| Field | Default | What it does |
| --- | --- | --- |
| `id` | required | The name a definition refers to: letters, digits, `_`, `.` and `-`, at most 128 characters. |
| `title` | required | What the console shows in the metric list. |
| `measure` | required | The async function. It receives a `Conversation` (`messages` with `role` and `text`, and `tools`, the names of the tools called) and returns a finite number. |
| `version` | `"1"` | Recorded with every run. Change it when the metric starts measuring something different. |

There are no environment variables. Installing `rb2-evaluations[analytics]` adds `rb2-analytics` for the scores table.

## How it works {#how-it-works}

- **Storage.** Four tables in the app's database: definitions, runs, results keyed by tenant, conversation and run, and the latest live scores keyed by tenant, conversation and definition. Only numbers, pass or fail, and error names are kept. No transcript and no text written by a judge is stored.
- **What a metric reads.** A snapshot of the messages people saw, user and assistant, and the names of the tools called. It never includes the agent's SDK memory, tool responses or credentials. A conversation over 20,000 events or one million characters is skipped and counted.
- **Selection.** Filters are combined with AND: annotation labels, tools called, user, agent, user properties and message counts. A label filter matches a conversation's current labels. Sampling hashes the seed with the tenant and conversation id, so the same seed draws the same sample. One selection reads at most 10,000 conversations or 20 seconds and reports when it was cut short. A run scores up to 100 conversations unless the definition raises the cap, to 1,000 at most.
- **Scores.** A check with a minimum or a maximum passes or fails, bounds included. With neither it is a measurement. A metric that raises records an error for that score, never a zero.
- **Runs.** The queue is stored, so queued runs resume after a restart. A run that was interrupted ends in error and keeps the scores it had. A conversation that changed after it was selected is skipped. The 100 most recent finished runs and up to 100 definitions are kept.
- **After the turn commits.** For a definition that scores live conversations, each saved turn puts its conversation in a background queue, and the turn never waits. The whole conversation is scored again and the latest score replaces the previous one. At most 1,000 conversations wait. More are dropped and counted.
- **Retention and erasure.** Erasing a conversation or a tenant deletes its results and live scores. A conversation whose content a retention purge removed is no longer selected, and its scores are no longer returned.
- **Routes and access.** Everything is under `/api/console/evaluations` and answers only calls the launcher signed. In the console an operator needs `admin:conversations:read` plus `admin:evaluations:read`, `admin:evaluations:manage` to save a definition, and `admin:evaluations:run` to queue or cancel a run.
- **Off.** `RAGBITS_DISABLE_EXTENSIONS=evaluations` removes the extension at deploy. `behind_feature_flag(evaluations(...))` gives an operator a switch on the console's Plugins page.

## Related {#related}

- [annotations](ext-annotations.html): the labels a definition selects conversations by.
- [simulations](ext-simulations.html): runs scripted customers against a test target, where evaluations reads what real ones said.
- [analytics](ext-analytics.html): where the scores of live conversations are charted.
- [Evaluation](evaluation.html): how annotations, evaluations and simulations fit together.
- [Configure in one place](extensions.html#configure-in-one-place): feature flags and what an operator can switch.
- Source: [`extensions/rb2-evaluations`](https://github.com/deepsense-ai/ragbits/tree/main/extensions/rb2-evaluations), used in [`examples/extension_tour`](https://github.com/deepsense-ai/ragbits/tree/main/examples/extension_tour).

<div class="next" data-ext-next></div>
