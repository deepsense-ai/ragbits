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

## Registering

A registration has two halves. The launcher's own — `--name`, `--autostart`, `--domain`, `--env` —
and the **execution provider's**, which is one opaque document the launcher passes through without
reading. `ragbits schema` prints what the provider of this deployment accepts in that half; on a
laptop it asks for a project directory, in a cluster it would ask for an image source and resource
limits. That is why none of those field names live in the launcher's argument parser
(@nb/adr/0031).

```sh
ragbits add --name travel --set path=examples/pydantic_travel --set port=8100
ragbits add --name travel -f travel.spec.json          # the same half, from a file
ragbits schema                                          # what --set / -f may contain here
```

`--set` takes dotted paths and keeps JSON types, so a nested spec is expressible from the command
line: `--set resources.cpu=500m`, `--set command='["uv","run","server.py"]'`. A `-f` file is JSON
or TOML by extension, and `--set` is merged over it.

**With a launcher running, `ragbits add` goes through its API** (`POST /ragbits/api/agents`), which
registers the project, persists it, and starts it — so it is serving before the command returns,
with no restart. **With no launcher running**, `ragbits add` writes a *declaration* into
`config.toml` instead, which the next `ragbits up` registers. `ragbits submit` is the same call with
`--no-start` available.

Whichever path, the provider's half is validated against the provider's schema first, and then the
provider resolves it: locally that means canonicalizing the directory, refusing one with no
`server.py` unless a `command` says otherwise, sniffing the framework, and allocating a port that
no other project reserves. Duplicate names are refused, as is a port another project already holds.
`ragbits remove <name>` unregisters (files untouched) — through the launcher when one is running, so
the project is stopped as well.

## Framework sniffing

When the spec leaves `framework` out, the local provider sniffs the project: it searches
`pyproject.toml` and `server.py` for the adapter's telltale strings
(`rb2-adapters-pydantic`/`pydantic_ai`, `rb2-adapters-claude`/`claude_agent`,
`rb2-adapters-openai`/`openai_agents`), first match wins. A project that matches nothing must set
`framework` explicitly — sniffing never guesses. This is provider work, not the launcher's: a project
a remote provider runs is not on this filesystem to sniff.

## Unix-socket transport

`--set uds=true` registers the agent at the default per-agent socket
(`$RAGBITS_HOME/state/agents/<name>.sock`); `--set socket=<path>` picks an explicit one. Both are
fields of the local provider's schema — a transport that only works when the launcher and the agent
share a host has no meaning for any other provider. Socket paths
are validated at registration time — absolute (launcher and agent resolve them from different
working directories) and under ~100 bytes (the kernel's `sun_path` limit) — so a bad path fails
with a clear message now instead of an obscure bind error at spawn. How the socket is actually
used is the [proxy's](serve-proxy-and-admin.md) business.
