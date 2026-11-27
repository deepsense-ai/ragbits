---
title: Health and metrics
eyebrow: Operate
lede: The routes an orchestrator probes, the metrics a scraper reads, and how to tell from either which part of a deployment is in trouble.
---

## Two processes, two sets of routes

A deployment is the **launcher**, which proxies requests and serves the console, and one or more **servers**, the Python processes that run your application. Each answers for itself.

| Process | Route | Answers | Who may call |
| --- | --- | --- | --- |
| launcher | `GET /health` | `ok`: the launcher is listening. | anyone |
| launcher | `GET /ragbits/livez` | `{"live": true}` | anyone |
| launcher | `GET /ragbits/readyz` | 200 or 503, with the reason. | anyone |
| launcher | `GET /ragbits/metrics`<br>`GET /ragbits/metrics/snapshot` | Metrics as Prometheus text, or the same numbers as JSON. | `admin:projects:read`, or anyone with the switch on |
| server | `GET /health` | `status`, the `instance` name and the installed `ragbits_version`. | anyone who can reach the server's port |
| server | `GET /api/host/livez` | `live` and the store's status. | anyone |
| server | `GET /api/host/readyz` | 200 or 503, with the reason. | anyone |
| server | `GET /api/host/metrics`<br>`GET /api/host/metrics/snapshot` | Metrics as Prometheus text, or as JSON. | the launcher only, or anyone with the switch on |

- The launcher answers `/health` itself. A server's own `/health` is reached on the server's port, not through the launcher.
- The `/api/host/*` routes are forwarded by the launcher like any other route of your application, to one instance.
- The `/api/host/*` routes are served by a server that owns the deployment's store, which is how the launcher starts one. A server you start by hand on the default store serves `/health` only.

## Liveness and readiness

**Liveness** asks whether to restart the process. Both `livez` routes answer `live: true` for as long as the process can answer at all. A process that is out of capacity or cannot reach something it depends on is still alive: restarting it would cut every reply in progress and fix nothing.

**Readiness** asks whether to send the process work. Both `readyz` routes answer 200 when ready and 503 when not, and the body says which of three things is wrong. Its shape, with example values:

```json
{
  "ready": false,
  "status": "capacity_exhausted",
  "components": {
    "store":    {"status": "ok",     "reason": "ok", "since": 1763020800, "failures": 0},
    "provider": {"status": "ok",     "reason": "ok", "since": 1763020800, "failures": 0},
    "capacity": {"status": "failed", "reason": "…",  "since": 1763024400, "failures": 3}
  }
}
```

<div class="table"><table>
<thead><tr><th><code>status</code></th><th>On the launcher</th><th>On a server</th><th>Whose problem</th></tr></thead>
<tbody>
<tr><td><code>ok</code></td><td colspan="2">Nothing has failed recently.</td><td>Nobody's.</td></tr>
<tr><td><code>store_unavailable</code></td><td>The launcher could not read or write its own store.</td><td>The conversation record cannot be reached. Checked on every probe.</td><td>The database, or the disk it lives on.</td></tr>
<tr><td><code>provider_unavailable</code></td><td>A call to the execution provider, which starts the processes that run turns, could not reach it.</td><td>A server does not report this one today.</td><td>The provider, or the network to it.</td></tr>
<tr><td><code>capacity_exhausted</code></td><td>A configured limit refused a new turn.</td><td>The server ran out of database connections.</td><td>You: raise the limit in <code>ragbits.toml</code>, or wait.</td></tr>
</tbody></table></div>

When more than one component has failed, `status` names the first of store, provider, capacity. The body always lists all three.

A component recovers when the next operation on it succeeds. A failure with nothing heard since turns into `degraded` after 60 seconds on the launcher and 30 seconds on a server: still visible in the body, no longer a reason to answer 503.

<div class="note"><span class="pet" data-pet="head"></span><p>The launcher's readiness is about the launcher. It does not tell you whether your application's server is up: for that use <code>ragbits status</code>, the console's overview, or the server's own <code>/health</code>.</p></div>

### Probes for an orchestrator

```yaml
livenessProbe:
  httpGet: {path: /ragbits/livez, port: 8000}
readinessProbe:
  httpGet: {path: /ragbits/readyz, port: 8000}
```

Port 8000 is the launcher's default. Give the startup probe a long allowance, because the launcher waits for your server's first start.

## Who may read the metrics

The probes are open because a probe has no credential to present and the answer names nobody. The metrics are closed by default: request and refusal rates are operational detail even when they name nobody.

- **Launcher metrics** need a console session, or an identity from your authenticating edge, that holds `admin:projects:read`. See [Operator access](operate-access.html).
- **Server metrics** answer only calls signed by the launcher.
- **The switch.** `RAGBITS_METRICS_OPEN=1` (also `true`, `yes`, `on`) in a process's environment makes its metrics routes answer anyone. Set it for the launcher, for the server, or both. A server the launcher starts as a local process inherits the launcher's environment, so setting it once opens both. For a server on a remote execution provider, set it under `[project.env]`.

<div class="note warn"><span class="glyph">!</span><p>With the switch on, the launcher's public address serves <code>/ragbits/metrics</code> to anyone, and forwards <code>/api/host/metrics</code> to anyone as well. Block both paths at your ingress, or keep the launcher's port off the public network.</p></div>

## What is measured

Every metric is a counter, a gauge or a histogram in the Prometheus text format. Nothing here needs a metrics library or an agent installed next to the process.

No label ever carries an identifier: no conversation, user, email, tenant or project. Each label has a fixed list of values, and a value outside the list is recorded as `other`. Seeing `other` at all is worth an alert.

### On a server

A **commit** below is the write that saves a finished turn to the conversation record.

| Family | What it tells you |
| --- | --- |
| `ragbits_host_admissions_total`<br>`ragbits_host_runs_live` | **Turn lifecycle.** Turns accepted or turned away, by `outcome` (`admitted`, `conversation_busy`, `capacity`, `refused`, `error`), and how many are running now. |
| `ragbits_host_commits_total`<br>`ragbits_host_commit_seconds` | **Persistence.** Commits by `outcome` and, for a refusal, its `reason`; and how long each took, split into the `prepare`, `write` and `total` phases. |
| `ragbits_host_commit_retries_total` | Commits answered from a record already written: a turn whose acknowledgement was lost and retried. Not new turns. |
| `ragbits_store_failures_total`<br>`ragbits_store_transaction_seconds` | Store operations that failed outright, and how long transactions stay open. |
| `ragbits_store_pool_exhaustions_total`<br>`ragbits_store_pool_wait_seconds`<br>`ragbits_store_connections` | **Capacity.** Requests that gave up because every database connection was lent out, how long callers waited for one, and how many are held. |
| `ragbits_store_claims_total` | Attempts to take a conversation for one turn. `busy` is a second message arriving while the first is still running; `budget_exhausted` is the deployment out of connections. |
| `ragbits_store_writer_guard_seconds` | How long a write waited for the store's single writer. |
| `ragbits_screening_checks_total`<br>`ragbits_screening_failures_total` | **Screening failures.** How often tool results and history were screened for credentials, and how often the detector itself failed, by `boundary` (`tool` or `history`). See [Credential screening](credential-screening.html). |
| `ragbits_host_scoped_read_seconds`<br>`ragbits_host_scoped_read_failures_total` | Reads of history, memory and files during a turn, and the console's reads, by `operation`. |

Series that compare one deployment with another carry a `backend` label (`redb`, `sqlite`, `postgres`) or a `mode` label. The JSON snapshot states both at the top.

### On the launcher

A **runtime** below is a process that runs agent turns. Depending on `[execution] mode` there is one shared pool, one per conversation or one per user, and a **placement** is the launcher finding or starting the runtime for a turn.

| Family | What it tells you |
| --- | --- |
| `ragbits_runtime_placements_total`<br>`ragbits_runtime_placement_seconds` | **Turn lifecycle.** Placements by `mode` and `outcome` (`placed`, `capacity`, `not_ready`, `unavailable` and the other refusals), and how long each took. |
| `ragbits_runtime_startup_seconds` | How long the provider took to bring a runtime up. |
| `ragbits_runtime_capacity_refusals_total` | **Capacity.** Placements a limit refused, by which `budget` was full: `claims`, `runtimes`, `active_turns` or `provider`. |
| `ragbits_runtime_active_turns`<br>`ragbits_runtime_claim_budget`<br>`ragbits_runtime_scopes` | Turns running now, the connection budget they count against, and how many runtimes are active or idle. |
| `ragbits_runtime_generations_total` | Runtimes brought up, by `reason`: `new`, `replaced` (one failed, or its server moved) or `adopted`. A rising `replaced` means runtimes are dying. |
| `ragbits_runtime_cleanup_total`<br>`ragbits_runtime_reconcile_total` | What idle cleanup and the periodic comparison with the provider did. `failed` is the value to watch in both. |
| `ragbits_provider_calls_total`<br>`ragbits_provider_call_seconds` | Calls to the execution provider by `call` and `outcome`, and how long they took. |
| `ragbits_scheduler_store_failures_total` | Failed reads or writes of the launcher's own store. |

There is no rate-limiting metric. Requests turned away for load show up as the `capacity` outcomes and the capacity families above.

## Wire up a scraper

1. Set `RAGBITS_METRICS_OPEN=1` where the launcher starts, and restart it. The server logs a warning at start saying its metrics are open.
2. Make sure the two metrics paths are not reachable from the public network.
3. Point your scraper at each process:

```yaml title="prometheus.yml"
scrape_configs:
  - job_name: helpdesk-launcher
    metrics_path: /ragbits/metrics
    static_configs:
      - targets: ["127.0.0.1:8000"]

  - job_name: helpdesk-server
    metrics_path: /api/host/metrics
    static_configs:
      - targets: ["127.0.0.1:8101"]
```

- 8000 and 8101 are the defaults for the launcher and for a single local server, which listens on loopback. Scrape it from the same machine.
- With several instances, scrape each one at its own address. A scrape sent through the launcher lands on a different instance each time.
- Counters restart from zero when a process restarts.

To compare two points in time without a scraper, save each process's `snapshot` route before and after. Counters differ by what happened in between; gauges show the current level.

## Per-turn tracing

Metrics count turns; they do not show one. For a trace of each turn with its model, tokens, cost and latency, install the [otel extension](ext-otel.html), which exports one OpenTelemetry span per turn to Langfuse or any OTLP backend.

<div class="next">
  <a href="credential-screening.html"><small>Previous</small>Credential screening</a>
  <a class="fwd" href="cli.html"><small>Next</small>CLI reference →</a>
</div>
