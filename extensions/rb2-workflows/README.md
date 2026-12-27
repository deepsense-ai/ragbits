# rb2-workflows

Configurable, operator-run workflows behind the launcher console — a serve extension.

The application supplies registrations (id, title, configuration and run-parameter schemas, an
executor) and two storage adapters (saved configuration, run history). The feature serves the
launcher-only `/api/console/workflows` contract the console's Workflows page reads: catalogue,
configuration, enable/disable, manual runs, run status, cancellation, history and the success
time series.

```python
from rb2.workflows import Workflow, workflows

app.use(
    workflows(
        Workflow(
            id="release-digest",
            title="Release digest",
            config=DigestConfig,
            params=DigestParams,
            executor=release_digest,
        ),
        Workflow(id="reindex", title="Search reindex", params=ReindexParams, executor=ReindexJobs()),
        configs=my_config_store,
        history=my_run_history,
    )
)
```

The distribution declares a `rb2.extensions` entry point, but installed alone it is inert:
no routes and no lifespan, only `features.workflows` announced as `{"enabled": false}`, until the
application hands over `workflows(...)`. See
[Configurable workflows](https://ragbits.dev/ext-workflows.html) and
[`examples/workflow_ops`](https://github.com/deepsense-ai/ragbits/tree/main/examples/workflow_ops).
