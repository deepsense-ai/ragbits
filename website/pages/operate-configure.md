---
title: Configure a deployment
eyebrow: Operate
lede: The reference for everything a deployment can set: the launcher's <code>ragbits.toml</code>, the storage backend, the environment the Python server reads, and the values an operator can change from the console.
---

## Where the launcher looks

Every `ragbits` command starts from the **project directory**: the working directory or its nearest ancestor that holds `.ragbits/`, `ragbits.toml`, `pyproject.toml`, `server.py`, `Cargo.toml` or `.git`. The **deployment home**, where the launcher keeps its state, is `.ragbits/` inside it, or the directory `RAGBITS_HOME` names.

The configuration file is the first of these:

1. The file `RAGBITS_CONFIG` names, resolved against the working directory.
2. `ragbits.toml` in the project directory. Check this one in beside the code.
3. `config.toml` in the deployment home. `ragbits init` writes this one.

None of them has to exist: a directory with a `server.py` runs on defaults. `ragbits up` reads the file at startup. To change a setting, edit the file and run `ragbits restart` for a daemon, or press Ctrl-C and run `ragbits up` in the foreground. Local shutdown uses the running deployment’s state, so it still works after a port change. [Run a project](operate.html) describes what the launcher does with these settings.

```toml title="ragbits.toml"
[project]
name = "helpdesk"
command = ["uv", "run", "python", "-m", "helpdesk.app"]
env = { RAGBITS_TENANT_ID = "acme" }

[server]
port = 8000
```

## The \[project\] table

Write only what differs from the default.

| Field | Default | Meaning |
| --- | --- | --- |
| `name` | `pyproject.toml`'s `[project] name`, else the directory name | The project's identity: its log file and its state directory carry it. Lowercase letters, digits and hyphens, starting and ending with a letter or digit, at most 63 characters. State it when the directory may be renamed. |
| `path` | The configuration file's directory | The directory the command runs in, relative to the configuration file. `ragbits init` writes it as an absolute path. |
| `command` | `["uv", "run", "server.py"]` | What starts the project's server. |
| `port` | `8101` | The port the server listens on, handed down as `PORT` and `AGUI_PORT`. `RAGBITS_PROJECT_PORT` overrides it. |
| `socket` | unset | A Unix socket the server binds instead of the port, relative to `path` and handed down as `AGUI_UDS`. The full path may be at most 100 bytes. It cannot be combined with `revisions`. |
| `env_file` | `.env` when the project has one | A file of `KEY=VALUE` lines, relative to `path`, added to the server's environment. A named file that is missing fails the start. |
| `env` | none | Variables for the server, applied over `env_file`. The names the launcher sets itself are refused: `PORT`, `AGUI_PORT`, `AGUI_UDS`, `RAGBITS_LAUNCHER`, `RAGBITS_INSTANCE_ID`, `RAGBITS_REVISION`, `RAGBITS_REPLICA` and `RAGBITS_LAUNCHER_PUBLIC_KEY`. |
| `autostart` | `true` | `false` starts the launcher and the console without the server. Start it later with `ragbits start`. |
| `framework` | Detected from `pyproject.toml` and `server.py` | The agent SDK's id: `pydantic_ai`, `claude_agent`, `openai_agents` or `ragbits`. Shown by `ragbits status` and used by `ragbits dev`. Empty when nothing is detected. |
| `revisions` | one implicit revision | `[[project.revisions]]` entries with weights and replicas. See [Revisions, rollouts and execution providers](operate-rollouts.html). |
| `config` | none | Settings for a remote execution provider, passed through unread. Same page. |
| `withhold_conversations` | `false` | `true` keeps conversation content out of the console for every operator, administrators included. |

## The \[server\] table

| Field | Default | Meaning |
| --- | --- | --- |
| `bind` | `127.0.0.1` | The address the launcher listens on. Any other address needs `public_url` and `[server.admin_auth]`; see [Loopback and public binds](operate.html#loopback-and-public-binds). |
| `port` | `8000` | The one port a browser uses. `RAGBITS_PORT` overrides it. |
| `public_url` | unset | The address browsers reach the launcher at, such as `https://helpdesk.acme.dev`. It becomes the server's `BASE_URL`. |
| `[server.admin_auth]` | unset | The authenticating proxy whose identity headers the launcher accepts. See [Operator access](operate-access.html). |
| `[server.console_auth]` | unset | Redirect sign-in providers and the session lifetime. See [Sign-in providers](sign-in.html). |

The rest of the file is documented where it is used: `[execution]` and `[provider]` on [Revisions, rollouts and execution providers](operate-rollouts.html), and `[remotes.<name>]` with `default_remote` on [Operator access](operate-access.html).

## The \[storage\] table {#storage}

A deployment has one store. It holds the project's record (conversations, turns and every extension's data) and the launcher's own state (console accounts, sessions and its signing key). `[storage]` chooses the engine.

| `backend` | Project's record | Launcher's state | Server processes |
| --- | --- | --- | --- |
| `redb` (default) | `.ragbits/state/ragbits.redb` | `.ragbits/state/registry.redb` | one |
| `sqlite` | `.ragbits/state/ragbits.sqlite` | `.ragbits/state/registry.redb` | one |
| `postgres` | a schema, `ragbits` by default | a second schema, `ragbits_launcher` by default | any number |

<div class="cards">
  <div class="card"><span class="id">redb</span><p>An embedded file with nothing to install or run. The right choice for one machine, and what you get with no <code>[storage]</code> table.</p></div>
  <div class="card"><span class="id">sqlite</span><p>The same single-machine shape with the record in a SQLite file. A home that already holds <code>state/ragbits.sqlite</code> stays on it while <code>backend</code> is unset.</p></div>
  <div class="card"><span class="id">postgres</span><p>The shared store. Required for a revision with more than one replica and for a remote execution provider. Nothing durable stays on the launcher's disk.</p></div>
</div>

| Field | Applies to | Meaning |
| --- | --- | --- |
| `backend` | all | `redb`, `sqlite` or `postgres`. |
| `path` | file backends | Another location for the record file. A relative path resolves against the launcher's working directory. |
| `dsn` | postgres | The connection string, for a development file. Prefer `RAGBITS_DB_DSN` in the launcher's environment, which wins and keeps the credential out of the file. |
| `schema` | postgres | The schema of the project's record. Default `ragbits`. |
| `launcher_schema` | postgres | The schema of the launcher's state. Default `<schema>_launcher`. It must differ from `schema`. |
| `pool_size` | postgres | Connections one server process may hold. Default 8. Must be stated when `[server] bind` is not loopback. |

```toml title="ragbits.toml"
[storage]
backend = "postgres"
schema = "acme_helpdesk"     # the launcher's state goes to acme_helpdesk_launcher
pool_size = 8
```

```bash
export RAGBITS_DB_DSN=postgresql://helpdesk:...@db.internal/helpdesk
ragbits up -d
```

- The project needs the PostgreSQL driver: `uv add "rb2-db[postgres]"`.
- Schema names are lowercase identifiers. `public` and names starting with `pg_` are refused. Both schemas are created on first use, so the database role needs the right to create them.
- The launcher's own connection accepts `sslmode` `disable`, `prefer` or `require`. Other modes are refused.
- On its first PostgreSQL start the launcher copies an existing `state/registry.redb` into the empty launcher schema and renames the file `registry.redb.imported`, so console accounts carry over. The project's record is not moved for you.
- Mismatches are refused at start: PostgreSQL fields with a file backend, `path` with `postgres`, or a file one engine wrote offered to the other. A store is never converted in place.

The launcher hands the choice to the server as `RAGBITS_DB_BACKEND`, plus `RAGBITS_DB_PATH` for a file or `RAGBITS_DB_DSN`, `RAGBITS_POSTGRES_SCHEMA` and `RAGBITS_DB_POOL_SIZE` for PostgreSQL. A server run without the launcher reads the same variables. With none set it opens `./.ragbits/ragbits.redb`.

### The state key

The launcher signs its calls to the project with a key it keeps in the store. Set `RAGBITS_STATE_KEY` (at least 32 characters) in the launcher's environment and the key is stored encrypted, which matters once the store is a database that is dumped and backed up. Keep the value with the deployment's other secrets: once the key is encrypted, the launcher refuses to start without it. The project never receives it.

## The launcher's environment

| Variable | Meaning |
| --- | --- |
| `RAGBITS_HOME` | The deployment home, instead of `.ragbits/` in the project directory. |
| `RAGBITS_CONFIG` | The configuration file. |
| `RAGBITS_PORT`, `RAGBITS_PROJECT_PORT` | Override `[server] port` and `[project] port`. Every command in the same shell agrees on them. |
| `RAGBITS_DB_DSN` | The PostgreSQL connection string. |
| `RAGBITS_STATE_KEY` | Encrypts the launcher's signing key at rest. |
| `RAGBITS_FRONTEND_DIST` | A built chat UI to hand the project instead of the installed one. Check [host compatibility](operate.html#extension-upgrades) before using wheel modules. |
| `RUST_LOG` | The launcher's log filter. Default `info,hyper=warn`. |

## The server's environment {#server-environment}

These are the variables the Python server reads. Set them in the project's `.env`, in `[project] env`, or in the environment of a server you run yourself. Under the launcher, the port or socket, `BASE_URL` and, on a public address, `AGUI_ALLOWED_ORIGINS` are set for you.

| Variable | Default | Meaning |
| --- | --- | --- |
| `AGUI_HOST`, `AGUI_PORT` | `127.0.0.1`, `8100` | The address and port `app.run()` binds. |
| `AGUI_UDS` | unset | A Unix socket to bind instead. |
| `BASE_URL` | `http://<AGUI_HOST>:<AGUI_PORT>` | The address a browser reaches the server at. OAuth callbacks are built on it, and an `https://` value makes session cookies `Secure`. |
| `AGUI_ALLOWED_ORIGINS` | `http://localhost:5173,http://localhost:5175` | Comma-separated origins allowed to call the server cross-origin with credentials. `*` is refused. An empty value means same-origin only. Left unset with a `BASE_URL` that is not local, the server refuses to boot unless `RAGBITS_AUTH_DISABLED` is set. |
| `AGUI_AGENT` | the first registered agent | The agent that serves a request which names none. |
| `RAGBITS_TENANT_ID` | `demo-tenant` | The tenant a request belongs to when its identity supplies none. |
| `RAGBITS_AUTH_DISABLED` | unset | `1`, `true` or `yes` answers every request as one synthetic user (`RAGBITS_USER_ID`, default `dev`). For local development only. A boot error when `BASE_URL` is a non-localhost `http://` address. |
| `RAGBITS_DISABLE_EXTENSIONS` | unset | Comma-separated extension ids to turn off in this process. Also applies to an app built with `create_app(discover_extensions=False)`. |
| `RAGBITS_TURNS_PER_HOUR` | `120` | Turns one user may start on `POST /agui` per hour. `0` lifts the cap. |
| `RAGBITS_SHARE_ACTIONS_PER_HOUR` | `60` | Invites and share links one user may create per hour. `0` lifts the cap. |
| `RAGBITS_SHARE_LOOKUPS_PER_HOUR` | `600` | Share links one user may open per hour. `0` lifts the cap. |
| `RAGBITS_PENDING_SHARE_TTL_DAYS` | `30` | Days a share addressed to someone without an account waits for their first sign-in. |
| `RAGBITS_MAX_REQUEST_BYTES` | `41943040` (40 MiB) | The largest `POST /agui` body, attachments included. A larger one answers `413`. |
| `RAGBITS_SSE_HEARTBEAT_S` | `5` | Seconds of silence before the server writes a keep-alive comment into an open reply stream, so a proxy on the path does not close it. `0` turns it off. |
| `RAGBITS_SHUTDOWN_BUDGET_S` | unset | Seconds the server has between SIGTERM and exit. Unset, the shutdown is not bounded. |
| `RAGBITS_METRICS_OPEN` | unset | Serves the server's metrics without a launcher-signed call. See [Health and metrics](operate-health.html). |

- A cap that is spent answers `429` with a `Retry-After` header. The counters of the three hourly caps above live in the server process: they reset on restart, and each replica grants the full allowance.
- A malformed number is ignored with a warning in the log, and the default applies.
- Two extensions add caps of their own: `RAGBITS_SIGN_IN_STARTS_PER_HOUR` (600, [auth](ext-auth.html)) and `RAGBITS_BUG_REPORTS_PER_HOUR` (20, [bugreports](ext-bugreports.html)).
- Uploads have no variable. The app turns them on in code with `app.set_uploads(True, max_bytes=..., max_count=..., max_total_bytes=..., allowed_mime_types=[...])`, and they are off by default.
- The storage variables are in [the storage section](#storage), and the three that control credential screening are on [Credential screening](credential-screening.html).

## Values an operator can change: config.py

A project made with `ragbits init` declares its values in one class, the **app config**. Each field has its default in code. Three markers decide where else a value may come from:

```python title="config.py"
from typing import Annotated

import rb2
from pydantic import Field


class Config(rb2.AppConfig):
    model: Annotated[str, rb2.Env("PYDANTIC_AI_MODEL")] = "openai:gpt-4o-mini"
    """The model the agent runs on."""

    turns_per_hour: Annotated[int, Field(ge=0), rb2.Env("RAGBITS_TURNS_PER_HOUR"), rb2.Editable()] = 120
    """Chat turns one user may start per hour; 0 lifts the cap."""

    max_request_bytes: Annotated[int, Field(ge=1), rb2.Env("RAGBITS_MAX_REQUEST_BYTES")] = 40 * 1024 * 1024
    """The largest chat request the server reads, attachments included."""

    openai_api_key: Annotated[str | None, rb2.Env("OPENAI_API_KEY"), rb2.Secret()] = None
    """The OpenAI API key."""


config = Config()
```

| Marker | Effect |
| --- | --- |
| `rb2.Env("NAME")` | The field reads that environment variable when it is set. A field without it reads nothing from the environment. |
| `rb2.Editable()` | An operator may change the field from the console while the project runs. |
| `rb2.Secret()` | The console shows only whether the field is set. A secret cannot be editable. |

A field's value is the first of: the console's value, the environment variable, the default. `server.py` serves the class with `app.set_app_config(config)`.

A field bound to one of the server's own variables is what the server uses for that setting. This works for the settings the server reads through the app config: `RAGBITS_TURNS_PER_HOUR`, `RAGBITS_SHARE_ACTIONS_PER_HOUR`, `RAGBITS_SHARE_LOOKUPS_PER_HOUR`, `RAGBITS_PENDING_SHARE_TTL_DAYS`, `RAGBITS_MAX_REQUEST_BYTES` and `RAGBITS_SSE_HEARTBEAT_S`. The scaffold declares all six and marks the three hourly caps editable, so you can raise a cap without a restart. The other variables in the table above are read from the environment only.

### The App config page

In the console, **Configuration → App config** lists every field with its value, where the value came from and who last changed it. The page appears when the project calls `set_app_config`.

- Reading the page needs the `admin:config:read` permission, which the Viewer role has. Changing or resetting a value needs `admin:config:manage`, which the Manager role has.
- Every value is validated against the field's annotation, and a value the field does not accept is refused.
- An edit applies at once on the instance that received it, and within five seconds on other instances that share the database.
- Resetting a field returns it to the environment's value or the default.
- A value that is read once at boot, such as the web channel's welcome text, keeps what it was given until a restart. The class decides what is editable, not the console.

<div class="next">
  <a href="operate.html"><small>Previous</small>Run a project</a>
  <a class="fwd" href="operate-rollouts.html"><small>Next</small>Revisions and rollouts →</a>
</div>
