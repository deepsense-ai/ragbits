# Workflow ops

Two application workflows served through `rb2-workflows` to the launcher console:

| Workflow | Executor | Shows |
| --- | --- | --- |
| `release-digest` | inline async function | configuration schema with a fixed field, run parameters, an immediate result, a failed run with a reason |
| `reindex` | `ReindexJobs` background adapter with `cancel` | `202` run handle, status polling, cancellation, disabled until an operator enables it |

`ops.py` holds the registrations and executors (plain application code); `server.py` composes
them with in-memory storage adapters through `app.use(workflows(...))`.

```sh
uv run examples/workflow_ops/server.py
```

The routes answer only launcher-signed tokens, so reach them through a launcher: start one with
`mise run server`, register this directory as a project, and open **Workflows** in the console.
See [Configurable workflows](../../docs/features/workflows/configurable-workflows.md).
