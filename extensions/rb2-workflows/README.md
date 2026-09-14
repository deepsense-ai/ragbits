# rb2-workflows

Configurable, operator-run workflows behind the launcher console — a serve extension.

The application supplies registrations (id, title, configuration and run-parameter schemas, an
executor) and two storage adapters (saved configuration, run history). The feature serves the
launcher-only `/api/console/workflows` contract the console's Workflows page reads: catalogue,
configuration, enable/disable, manual runs, run status, cancellation and history.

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

There is no entry point: installing the package turns nothing on. See
[Configurable workflows](../../docs/features/workflows/configurable-workflows.md) and
[`examples/workflow_ops`](../../examples/workflow_ops/README.md).
