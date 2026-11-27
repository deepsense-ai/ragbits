---
title: workflows
head_title: workflows · ragbits v2 extensions
eyebrow: Extension
lede: Operator-run automations: your app registers each workflow, and the console configures, enables, runs and inspects it.
meta:
  - Package <code>rb2-workflows</code>
  - Shows up in the console
---

## Use case {#use-case}

**Operations the team lead runs from the console.** Acme wants a release digest for `#releases` every week and, now and then, a rebuilt search collection. Today both need a developer with shell access.
{: .uc }

Acme Helpdesk is the support agent every extension page uses as its example. With workflows on, each of the two is a workflow: an id, a title, a schema for its configuration, a schema for the parameters of one run, and an executor, the code that performs a run. The team lead, as an operator in the admin console, fills in the forms, presses <i>Run</i> and reads the result. The extension owns everything around a run and never what the run does or when it fires.

## Set it up {#set-it-up}

```bash
uv add rb2-workflows
```

Installing the package turns nothing on. Workflows stay off until the app lists `workflows(...)` with its registrations and two stores.

Acme borrows its two workflows from [`examples/workflow_ops`](https://github.com/deepsense-ai/ragbits/tree/main/examples/workflow_ops). The digest has an inline executor: an async function that the run request waits for. Configuration and parameters are pydantic models, and the console builds its forms from them. A field made with `fixed(...)` is shown read-only and never saved.

```python title="ops.py"
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from rb2.workflows import RunContext, RunResult, RunUpdate, Workflow, fixed


class DigestConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    audience: str = Field("#releases", title="Audience", min_length=1, max_length=80)
    kinds: list[Literal["feat", "fix", "chore"]] = Field(["feat", "fix"], title="Entry kinds")
    max_items: int = Field(10, title="Maximum entries", ge=1, le=50)
    source: str = fixed("changelog", title="Source")


class DigestParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    since_hours: int = Field(72, title="Look back (hours)", ge=1, le=24 * 30)


async def release_digest(context: RunContext[DigestConfig, DigestParams]) -> RunResult:
    entries = ...  # the changelog entries of the wanted kinds inside the window
    if not entries:
        return RunResult(status="failed", summary="Nothing to announce", error="No matching entries in the window")
    return RunResult(
        status="success",
        summary=f"{len(entries)} entries for {context.config.audience}",
        output={"entries": entries, "source": context.config.source},
    )
```

The reindex takes longer than a request should wait, so its executor is a background one: an object that starts the work and answers for it later. Adding `cancel` is what makes the workflow cancellable.

```python title="ops.py"
class ReindexJobs:
    async def start(
        self, context: RunContext[ReindexConfig, ReindexParams]
    ) -> str: ...  # start the work where you run such things; return your own handle for it

    async def status(
        self, handle: str
    ) -> RunUpdate: ...  # e.g. RunUpdate(status="running", summary="2/5 batches of documents")

    async def cancel(self, handle: str) -> None: ...  # stop it
```

Each workflow is one registration. The digest is on from the start; the reindex waits for an operator to enable it.

```python title="ops.py"
def registrations(jobs: ReindexJobs | None = None) -> list[Workflow]:
    return [
        Workflow(
            id="release-digest",
            title="Release digest",
            description="Summarize recent changelog entries for an audience.",
            config=DigestConfig,
            params=DigestParams,
            executor=release_digest,
            triggers=("manual", "weekly"),
            enabled_by_default=True,
        ),
        Workflow(
            id="reindex",
            title="Search reindex",
            description="Rebuild one search collection in batches; can be stopped mid-way.",
            config=ReindexConfig,
            params=ReindexParams,
            executor=jobs or ReindexJobs(),
            production=False,
        ),
    ]
```

List the extension with the registrations and the two stores. The in-memory ones are per process and forget everything on restart; in production pass stores over your own database.

```python title="server.py"
from ops import registrations as ops_workflows
from rb2.workflows import MemoryConfigStore, MemoryRunHistory, workflows

app.configure(
    [
        workflows(*ops_workflows(), configs=MemoryConfigStore(), history=MemoryRunHistory()),
    ]
)
```

## What people see {#what-people-see}

<figure class="shot pair"><a href="assets/tour/workflows-console.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/workflows-console.webp" width="1600" height="950" loading="lazy" alt="The Workflows page: two workflows, success rate 100% over 3 runs, and the list with Configure and Run buttons."></a><a href="assets/tour/workflows-run.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/workflows-run.webp" width="1600" height="950" loading="lazy" alt="The Run Release digest panel showing a success result: 2 entries for #releases."></a><figcaption>Console → <i>Workflows</i>: enable, configure and run each workflow. An inline run answers at once; a background run can be cancelled while it runs.</figcaption></figure>

- **In the console, the Workflows page:** how many workflows are registered and enabled, the success rate over 24 hours, 7 days or 30 days, and the list with each workflow's triggers, its switch and its last run.
- **Configure:** a form built from the configuration schema. Fixed fields are listed read-only.
- **Run:** a form built from the run parameters, then the result. For a background run the panel follows the status and offers <i>Cancel run</i> when the executor supports it. Each workflow keeps its run history.

## Options {#options}

| Option | Default | What it does |
| --- | --- | --- |
| `*registrations` | none | The `Workflow` objects. A duplicate id fails the app at startup. |
| `configs` | required | A `WorkflowConfigStore`: each workflow's switch and saved configuration. `MemoryConfigStore()` is the reference one. |
| `history` | required | A `WorkflowRunHistory`: where runs are kept. `MemoryRunHistory()` is the reference one. |
| `source` | `None` | An async function returning more registrations, read again on every request, for workflows your app defines while it runs. |
| `clock` | `None` | Replaces the time source in tests. |

The fields of a `Workflow`:

| Field | Default | What it is |
| --- | --- | --- |
| `id` | required | The stable key: lower-case letters, digits, `-` and `_`, at most 64 characters. |
| `title` | required | The name in the console. |
| `executor` | required | An async function returning a `RunResult` (inline), or an object with async `start` and `status` (background). |
| `config` | `NoConfig` | The pydantic model of the saved configuration. The default has nothing to configure. |
| `params` | `None` | The pydantic model of one manual run. With `None` the console offers no <i>Run</i> button and only your own trigger starts the workflow. |
| `description` | `""` | A line under the title. |
| `triggers` | `("manual",)` | Labels shown in the list. They are display only: the extension schedules nothing. |
| `production` | `True` | Whether the list marks the workflow as production or test. |
| `enabled_by_default` | `False` | The switch before an operator has touched it. |

An inline `RunResult` has the status `success`, `failed`, `pending`, `skipped`, `approved` or `rejected_by_user`, with a `summary`, an `error` and an `output` dict. Only `success` and `failed` count in the success rate.

## How it works {#how-it-works}

- **Before a run.** A disabled workflow is refused. The parameters and the saved configuration are validated against their schemas, so the executor receives typed models in a `RunContext`, never raw JSON. A validation error names the field and never echoes the rejected value.
- **Inline runs.** The request awaits the executor and answers with the finished run. An executor that raises ends the run `failed`, with the exception as its error.
- **Background runs.** `start` returns a run handle, the executor's own reference to the run. It is stored with the run and never served. The request answers `202` with a queued run, and every status request asks `status(handle)` again until the run is final. The extension holds no task: your executor owns the work.
- **Cancellation.** Only a background executor with `cancel` offers it. A cancel calls `cancel(handle)` and then reads the status again. Any other workflow answers `409`.
- **Storage.** The extension declares no tables. Configuration and runs live in the stores you pass, so erasing a conversation or a tenant removes nothing of them. A finished run is final: `advance` on your history must be one conditional write, and `verify_run_history` from `rb2.workflows.contract` checks that in your test suite.
- **Routes.** `/api/console/workflows` serves the catalogue with each workflow's schemas and statistics, the success-rate series, configuration, the switch, runs, run status and cancellation. The routes answer only tokens minted by the launcher, the process that serves the console. The console permissions are `admin:workflows:read`, `admin:workflows:manage` to configure and `admin:workflows:run` to start and cancel.
- **Your own triggers.** The catalogue is the extension's state: take it with `ExtensionState("workflows")` in a route and call `run(workflow_id, params, trigger="weekly")` from the cron or webhook you already have. The run lands in the same history under the same rules.
- **Off means off.** Without a `workflows(...)` entry there are no routes. `disabled("workflows")` in the list, or `RAGBITS_DISABLE_EXTENSIONS=workflows` at deploy, removes a configured one.

## Related {#related}

- [simulations](ext-simulations.html): the other thing an operator starts from the console, rehearsals against a test target.
- [evaluations](ext-evaluations.html): queue a scoring run over recorded conversations.
- [otel](ext-otel.html): traces of the agent's turns in your tracing backend.
- [Configure in one place](extensions.html#configure-in-one-place): the `app.configure([...])` list, feature flags and what an operator can switch.
- Source: [`extensions/rb2-workflows`](https://github.com/deepsense-ai/ragbits/tree/main/extensions/rb2-workflows), used in [`examples/workflow_ops`](https://github.com/deepsense-ai/ragbits/tree/main/examples/workflow_ops) and [`examples/extension_tour`](https://github.com/deepsense-ai/ragbits/tree/main/examples/extension_tour).

<div class="next" data-ext-next></div>
