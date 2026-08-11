# The agent registry and `config.toml`

The launcher's job is "all my agents on this machine." Its registry is one global TOML file —
`$RAGBITS_HOME/config.toml` (default: the XDG config dir for `ragbits`; `RAGBITS_HOME` overrides the
whole home, which is how a repo-local dev setup keeps its own registry). Logs, sockets, and the
daemon's pid file live under the same home, in `state/`. There is no database and no per-project
config discovery: a registered agent lives in an arbitrary directory, and the registry points at
it.

## The record

`config.toml` holds one `[server]` table (just `port`, default `8000`) and one `[agents.<name>]`
table per agent:

| Field | Meaning | Default |
| --- | --- | --- |
| `path` | Project root the agent's command runs in | required |
| `framework` | Adapter id matching the Python side's `rb2.adapters` entry points: `pydantic_ai`, `claude_agent`, `openai_agents` | sniffed (see below) |
| `command` | What starts the agent's own AG-UI server | `["uv", "run", "server.py"]` |
| `port` | The agent server's loopback TCP port, handed down as `PORT`/`AGUI_PORT` | allocated |
| `socket` | Unix socket the agent binds *instead of* the port (same-host transport). The port stays reserved so clearing this field drops the record back to TCP | unset |
| `autostart` | Start this agent when `ragbits up` starts | `true` |
| `env_file` | Env file **relative to `path`**, merged over the inherited environment | unset |
| `domain` | The agent's own domain (e.g. `support.acme.com`); unset means it is reached at the launcher's path route `/{name}/` | unset |

Ports are allocated sequentially from `8101` at registration time — one past the highest
registered port, probed for bindability — and written into the registry. **A registered port is
never silently reallocated**; what the file says is what the agent gets.

## Names

The agent name is the registry key, the reverse-proxy route segment (`/{name}/…`), and the log
file stem (`state/agents/<name>.log`). It must match `[a-z0-9-]+` — validated at registration,
because a name that can't be a URL segment or a file name would fail later in a worse place.
(This is a different vocabulary from extension ids, which are `[a-z][a-z0-9_]*` on the Python
side — an agent is a deployment unit, an extension a feature unit.)

## Registering: `ragbits add` vs `ragbits submit`

Both accept the same spec — one shape (`AgentSpec`) for both entry points, so they cannot drift
in how defaults are filled:

- **`ragbits add --name <n> --path <dir> [--framework …] [--command …] [--port …] [--uds | --socket <path>] [--env-file …] [--domain …]`**
  writes the registry file offline. The next `ragbits up` serves the agent.
- **`ragbits submit …` (same flags, plus `--no-start`)** POSTs the spec to a *running* launcher
  (`POST /ragbits/api/agents`). The server resolves it under a write lock (two concurrent
  submissions cannot allocate the same port), persists the registry file — a submission that
  fails to persist is rolled back and refused, never left memory-only — and, unless `--no-start`,
  starts the agent and waits for its `/health`. This is the point of the
  [daemon](daemon-and-lifecycle.md): new agents land without a restart.

Resolution validates the name, canonicalizes the path (it must exist), and refuses a directory
with no `server.py` unless an explicit `command` says how the agent starts. Duplicate names are
refused — `ragbits remove <name>` deletes a record (files untouched).

## Framework sniffing

When `--framework` is omitted, the launcher sniffs the project: it searches `pyproject.toml` and
`server.py` for the adapter's telltale strings (`rb2-adapters-pydantic`/`pydantic_ai`,
`rb2-adapters-claude`/`claude_agent`, `rb2-adapters-openai`/`openai_agents`), first match
wins. A project that matches nothing must pass `--framework` explicitly — sniffing never guesses.

## Unix-socket transport

`--uds` registers the agent at the default per-agent socket
(`$RAGBITS_HOME/state/agents/<name>.sock`); `--socket <path>` picks an explicit one. Socket paths
are validated at registration time — absolute (launcher and agent resolve them from different
working directories) and under ~100 bytes (the kernel's `sun_path` limit) — so a bad path fails
with a clear message now instead of an obscure bind error at spawn. How the socket is actually
used is the [proxy's](serve-proxy-and-admin.md) business.
