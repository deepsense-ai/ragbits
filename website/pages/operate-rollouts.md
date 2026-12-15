---
title: Revisions and rollouts
eyebrow: Operate
lede: Run two builds of a project side by side, move people from one to the other a share at a time, and take them back if it goes wrong. Then choose where the launcher runs the project's processes: on its own machine, or behind a separate provider service.
---

## Declare revisions

The names `v1` and `v2` below label two **application builds** running on Ragbits v2. To bring an older Ragbits application across, see [Move from v1 to v2](migration.html). Before sharing a store, verify that both builds can read and write the same formats. Changing weights cannot undo a schema upgrade. See [Backup and recovery](operate-backup.html).

A **revision** is one build of your project that the launcher keeps running: its own code or image, a share of the traffic and a number of replicas. Each replica is one server process, called an **instance**. A project with no revisions declared is one instance of one revision named `default`.

Revisions are tables under `[project]` in `ragbits.toml` (see [Configure a deployment](operate-configure.html) for the file itself):

```toml title="ragbits.toml"
[storage]
backend = "postgres"            # the DSN comes from RAGBITS_DB_DSN

[project]
name = "helpdesk"

[[project.revisions]]
id = "v1"
weight = 90

[[project.revisions]]
id = "v2"
weight = 10
path = "/srv/helpdesk-next"     # another checkout; v1 runs in the project's own directory
ports = [8111]                  # optional: a fixed port for its one replica
```

| Field | Default | Meaning |
| --- | --- | --- |
| `id` | required | Lower-case letters, digits and hyphens; unique in the project. Instances are named `<project>--<id>-<replica>`, and that name may be at most 63 characters. |
| `weight` | `1` | The revision's relative share of traffic. `0` keeps its instances running and assigns nobody to it. |
| `replicas` | `1` | How many instances the revision runs. At least 1. |
| `ports` | allocated | Local runs only: one TCP port per replica. Left out, ports are picked on each start, above the project's own. List them when a replica needs a stable address. |
| `path`, `command`, `env_file` | the project's | Local runs only: the directory, start command and env file of this revision. Use an absolute `path`; `env_file` is relative to it. |
| `config` | `[project.config]` | The provider's settings for this revision, such as its image. See [Image-based projects](#image-based-projects). |

The launcher refuses to start when two revisions share an `id`, when every weight is `0`, or when the project also sets `socket`: revisions listen on TCP.

<div class="note warn"><span class="glyph">!</span><p>The default embedded store is one file that one server process owns, and the launcher hands every local instance the same file. Run more than one instance on <code>backend = "postgres"</code>. With <code>redb</code> or <code>sqlite</code> the launcher refuses a revision with <code>replicas</code> above 1, and refuses a remote execution provider altogether.</p></div>

## How a request reaches a revision

The launcher gives every caller a stable **cohort key**, an opaque string it hashes to pick first a revision and then a replica. The same key lands on the same instance for as long as the weights stay as they are and the instance is reachable. Nothing is stored: the choice is computed again on every request.

1. The key is the `ragbits_cohort` cookie when the request carries one. Otherwise it is the `session_id` cookie, and otherwise the `Authorization` header. These are used only as hash input.
2. A request with none of the three gets a new random key, returned as `ragbits_cohort` (`HttpOnly`, `SameSite=Lax`, one year). The cookie is only set when there is more than one instance to choose from.
3. The key, salted with the project name, is hashed into a number below the sum of all weights. Revisions own consecutive ranges of those numbers in the order they are declared, each as wide as its weight.
4. Inside the revision, the replica is chosen by a second hash of the key against each instance name. Changing `replicas` never moves anyone to another revision.
5. If no instance of the assigned revision accepts a connection, the request is served by another reachable instance, even from a revision with weight 0. Zero weight prevents cohort assignment but leaves the instance eligible for failover.

Every proxied response reports who answered it:

| Response header | Value |
| --- | --- |
| `x-ragbits-revision` | The revision id, or `default` for a project without revisions. |
| `x-ragbits-instance` | The instance name, for example `helpdesk--v2-0`. |

No request header forces a revision. To reach a particular one, vary the `ragbits_cohort` cookie (8 to 64 letters, digits, hyphens or underscores) until the response names it, or give it all the weight on a staging deployment.

## Three rules for the weight table

A rollout is an edit to the weights. A cohort's revision follows from the sum of the weights and their order, so the shape of the edit decides who moves. Nothing checks these rules for you.

<div class="cards">
  <div class="card"><span class="id">Keep the total</span><p>Pick a budget, such as 100, and only move weight between revisions. A different total reshuffles everyone, including people who were meant to stay.</p></div>
  <div class="card"><span class="id">Append, never reorder</span><p>Ranges follow the declared order. Inserting or swapping a revision shifts every range after it. Add new revisions at the end, at weight 0.</p></div>
  <div class="card"><span class="id">Remove only at weight 0</span><p>A revision at weight 0 owns an empty range, so removing it moves nobody. Removing a weighted one breaks both rules above at once.</p></div>
</div>

## Roll out and roll back

Weights are read from `ragbits.toml` when the launcher starts. The console and the CLI do not change them, so each step is an edit of the file followed by a restart of the launcher.

| Step | Weights | Who moves |
| --- | --- | --- |
| Before | `v1: 100` | Nobody. |
| 1. Add the new build | `v1: 100`, `v2: 0` | Nobody. `v2` runs with no assigned cohorts. |
| 2. Canary | `v1: 90`, `v2: 10` | About a tenth of the cohorts move to `v2`. |
| 3. Widen | `v1: 50`, `v2: 50` | About four more tenths move. The first canary cohorts stay on `v2`. |
| 4. Cut over | `v1: 0`, `v2: 100` | The rest move. `v1` still runs. |
| 5. Retire | `v2: 100` | Nobody. Delete the `v1` table. |

1. Edit the weights in `ragbits.toml`, keeping the three rules.
2. Restart the launcher: `ragbits down` then `ragbits up --daemon`, or whatever restarts it in your deployment.
3. Check the result. Before assigning cohorts to a revision, ask its instance directly. On a local run, request `/health` on the replica's port (pin it with `ports`), and read its log in `state/agents/<instance>.log`. The answer names the instance. Once it has weight, read `x-ragbits-revision` on real responses.

```bash
curl -s http://127.0.0.1:8111/health                     # the v2 replica, on its pinned port
curl -s -o /dev/null -D - https://helpdesk.example.com/api/config | grep -i x-ragbits
```

**To roll back**, walk the table backwards. From step 3, setting `v1: 100`, `v2: 0` returns exactly the cohorts that moved and nobody else. Do not roll back by deleting a revision that still has weight.

<div class="note warn"><span class="glyph">!</span><p>A canary whose instances are down is silent: its cohorts are served by the other revision. Read <code>x-ragbits-revision</code> after every step.</p></div>

## What a rollout keeps and what it does not move

- **A reply that is streaming stays where it started.** The instance is chosen before the request body is read and is never changed mid-request. A cohort moves on its next request.
- **A restart cuts streams.** Replies passing through the launcher end when it restarts. With local processes the launcher also stops its instances on the way down: it signals each one to terminate and kills it after 5 seconds.
- **Conversations are not moved, because they are not per revision.** With local processes the launcher hands every instance the deployment's one store, so a person who changes revision keeps their history, and a rollback finds what they wrote on the new build. A remote provider's instances receive the project's `env` and nothing from `[storage]`: point every revision at the same database yourself, through `[project.env]` or the provider's secrets.
- **An instance's own state directory is not shared.** Each instance gets a private directory (`RAGBITS_STATE_DIR`). Files your code writes there stay with that instance and do not follow a cohort to another revision. A remote provider decides what backs the directory and when it is deleted.

## Execution providers

An **execution provider** is where the launcher runs a project's instances. It starts them, reports their addresses and health, and stops them. The launcher still decides which cohort reaches which instance and proxies the traffic.

<div class="cards">
  <div class="card"><span class="id">local</span><p>The default, built into the launcher. Each instance is a child process on the launcher's machine, with its log in <code>state/agents/&lt;instance&gt;.log</code> under the deployment home.</p></div>
  <div class="card"><span class="id">remote</span><p>A separate service the launcher calls over HTTP. It runs container images instead of directories, and must pass the launcher’s startup handshake.</p></div>
</div>

One provider is chosen at startup and kept for the life of the process. A second environment is a second deployment.

### Point the launcher at a provider

```toml title="ragbits.toml"
[provider]
kind = "remote"
url = "https://ragbits-provider.internal"

[provider.timeouts]         # all optional
startup_s = 900
```

| Key | Default | Meaning |
| --- | --- | --- |
| `kind` | `local` | `local` or `remote`. |
| `url` | required for `remote` | The provider's base URL. Must be `https://` unless the host is loopback. |
| `credential` | none | Sent unchanged as the `Authorization` header of every call. Prefer the `RAGBITS_PROVIDER_CREDENTIAL` environment variable, which wins over the file. |
| `insecure` | `false` | Allows plain `http://` to another host and a missing credential. For a development provider only. |
| `timeouts.reachability_ms` | 1000 | The connection check per instance when the proxy picks one. |
| `timeouts.health_ms` | 5000 | One `/health` request to an instance. |
| `timeouts.startup_s` | 600 | How long a newly applied project may take to become healthy. |
| `timeouts.request_s` | 15 | One call to the provider itself. |

The local provider uses fixed budgets: 250 ms, 2 s and 30 s for the first three.

### Provider versions

The launcher makes separate checks for the [project protocol](https://github.com/deepsense-ai/ragbits/blob/main/contract/execution-provider/v1.md) and [scoped runtimes](https://github.com/deepsense-ai/ragbits/blob/main/contract/execution-provider/v3.md). Protect this connection because the project's environment can include secrets.

1. **Project operations require contract version 2.** The launcher calls `GET /v1/info` and requires `contract_version: 2`. The URL prefix stays `/v1/` for capabilities, registration schema and project operations. An unreachable provider, rejected credential or version mismatch stops startup. A provider returning 3 here fails even if it implements scoped runtimes.
2. **Scoped runtimes use version 3 alongside version 2.** The scheduler reads `GET /v3/capabilities` to discover execution modes. If that request fails or lists no modes, the launcher assumes only `pooled`. The local provider also supports only `pooled`. A deployment requesting `conversation` or `user` needs a provider advertising that mode and implementing the corresponding `/v3/` runtime calls. Startup refuses an unsupported mode.

### Image-based projects {#image-based-projects}

With a remote provider the project has no directory on the launcher's machine. `path`, `command`, `framework`, `socket` and `env_file` do not apply, and `name` is required. What to run goes in `[project.config]`, a table the launcher forwards to the provider without reading it:

```toml title="ragbits.toml"
[provider]
kind = "remote"
url = "https://ragbits-provider.internal"

[storage]
backend = "postgres"

[project]
name = "helpdesk"

[project.config]
source = { kind = "image", ref = "ghcr.io/acme/helpdesk:1.4.0" }
resources = { cpu = "500m", memory = "1Gi" }
storage = "10Gi"
```

- `ragbits schema` prints the JSON Schema of `[project.config]` for the active provider. It asks the running launcher (sign in first with `ragbits login --local`); with no launcher running it prints the local provider's schema.
- Nothing builds the image for you. Build and push it with your own pipeline, then name it in `ref`. A new image is an edit of the file and a restart, or a new revision with its own `config`.
- The `rb2` Python distribution installs `ragbits-conform`. Run `uv run ragbits-conform --image ghcr.io/acme/helpdesk:1.4.0` with Docker available to check the standalone image against the [agent-image contract](https://github.com/deepsense-ai/ragbits/blob/main/contract/agent-image/v2.md). Test host and agent registration and scoped execution separately with the intended provider. The image check does not exercise that handshake.
- `ragbits stop` is refused on a remote provider, because removing the workloads would delete their volumes. A weight of 0 stops new cohort assignments. To isolate a faulty build completely, also remove it from the provider’s reachable instances while preserving its data.

<div class="next">
  <a href="operate-configure.html"><small>Previous</small>Configure a deployment</a>
  <a class="fwd" href="operate-backup.html"><small>Next</small>Backup and recovery →</a>
</div>
