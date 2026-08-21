# Serving: supervision, the reverse proxy, and `/admin`

`ragbits up` is the launcher's serving mode: it starts every `autostart` agent, supervises the
processes, reverse-proxies each agent under `/{name}/…`, and serves its own admin surface. The
whole thing binds **127.0.0.1 only** and is unauthenticated by design — it is a local dev tool; a
non-local bind must grow auth first, as a hard requirement, not a TODO.

## Supervision

Each agent is spawned from its registered `command` in its project directory, **into its own
process group**. That detail is load-bearing: the default command is `uv run server.py`, which
spawns a child python — killing only the direct child would leak the actual server. Stop signals
the *group*: SIGTERM, then SIGKILL after a 5-second grace. This is the constitution's
cancellation rule applied to processes — stopping an agent tears down all of its work.

The environment handed to the child, in order:

| Variable | Meaning |
| --- | --- |
| `PORT`, `AGUI_PORT` | The registered port (both names, so existing servers need no code change) |
| `AGUI_UDS` | The registered unix socket, when the record has one — the serve layer prefers it over host/port, so the same `server.py` binds either way |
| `RAGBITS_FRONTEND_DIST` | A built chat UI, when one is discoverable (an explicit `RAGBITS_FRONTEND_DIST` on the launcher wins; otherwise the dev checkout's `frontend/apps/chat/dist`). The serve layer mounts it at `/` for apps that never called `set_frontend` |
| the `env_file` entries | Merged after the above, so a project can override any of them — including pointing at its own frontend build |
| `RAGBITS_LAUNCHER=1` | Set **last**, after the env file, and deliberately not overridable: it states a fact about the deployment — a launcher supervises this process — rather than a preference. It is not a credential (any process can set it for itself), so nothing authorizes on it; it decides only whether a feature announces itself, as [statistics](#statistics) does |
| `RAGBITS_INSTANCE_ID`, `RAGBITS_LAUNCHER_PUBLIC_KEY` | Also set last, and for these it is the security property rather than hygiene: they are how the project recognizes a launcher call — the key it verifies the signature against, and the audience that call must name. A project able to set either would be a project choosing which launcher to trust |

Note the frontend hand-off is only a path: the Python server verifies at boot that the dist's
`ragbits-ui.json` manifest actually bundles the UI of every enabled extension (see
[deploy-time composition](../extensions-and-plugins/deploy-time-composition.md)). The launcher
does not run `ragbits-ui build` itself; a stale dist fails loudly at agent boot, not silently in a
browser.

Stdout and stderr go to `state/agents/<name>.log` (append). `ragbits logs <name> [--follow]
[--tail N]` reads it; the admin API serves the same tail.

Startup is verified, not assumed: after spawning, the launcher polls the agent's `/health` (up to
30 s) and reports an agent that exited early or never answered, pointing at its log. Health is
also how live state is derived: `healthy` (answers `/health` — even if someone else runs the
process on that port, e.g. `uv run server.py` by hand; the proxy works either way), `starting`
(process alive, not answering yet), `stopped`.

## The reverse proxy

Every path that isn't the launcher's own is an agent route: `/{agent}` and `/{agent}/{*rest}`
proxy to the agent's upstream — loopback TCP, or the registered unix socket — at `/{rest}`. The
passthrough covers the Python server's full surface (`POST /agui` SSE, `/api/*`, `/blobs/*`,
`/health`, the statically hosted chat UI), so:

- **Bodies stream both ways, never buffered** — SSE frames flow as produced, blob downloads never
  land in launcher memory, and no compression layer sits on these routes.
- **Disconnect propagation is free by construction**: when the client drops, the proxy drops the
  upstream connection and the Python server's cancellation path fires — the cancellation rule
  holds end to end through the proxy.
- Hop-by-hop headers (RFC 9110 §7.6.1) are stripped; everything else passes verbatim, plus an
  `x-forwarded-prefix: /{agent}` header so the upstream can build prefix-aware URLs.
- A bare `/{agent}` redirects to `/{agent}/` — the chat UI is built with relative asset URLs, and
  the trailing slash is what makes `./assets/…` resolve under the agent's prefix.

An agent with a `domain` configured is addressed by that domain instead of the path route; the
chat URL the launcher prints and shows in `/admin` is always the user-facing address, never the
internal upstream port.

## The admin surface

The launcher's home page (`/`, with `/admin` as a permanent redirect) is a dashboard over
`/ragbits/api/*`:

| Endpoint | What it serves |
| --- | --- |
| `GET /ragbits/api/overview` | Stats (agents, running count, uptime) and read-only settings (version, server port, home dir, config path) |
| `GET /ragbits/api/agents` | Every registered agent: framework, port/socket, autostart, live state, chat URL |
| `GET /ragbits/api/agents/{name}` | One agent in full: registry record, live state, log path, and — when the agent answers — its own `GET /api/config` verbatim under `live` (`features`, `ui.plugins`, auth, connections, uploads). A stopped or unreachable agent yields `live: null`, never an error |
| `POST /ragbits/api/agents` | Live submission (see [the registry](registry-and-config.md)) |
| `POST /ragbits/api/agents/{name}/start`, `…/stop` | What `ragbits start` / `ragbits stop` call — the server owns the process handles, so the CLI acts through it |
| `GET /ragbits/api/agents/{name}/logs?tail=N` | The agent's log tail |

The per-agent page's `live` block is where installed serve extensions become visible: `features`
keys and the `ui.plugins` list are reported exactly as the agent serves them. Settings are edited
in `config.toml` or via the CLI — the page only points at them.

## Project analytics

The **Analytics** entry in the console's sidebar opens the dashboard at `/ragbits/admin/analytics`
(the old `/ragbits/analytics/` URL redirects there). It discovers
running projects through `/ragbits/api/agents`; a project appears when its live configuration
announces `features.analytics.panel`.

Each project serves one snapshot from `GET /api/analytics/facts`. That snapshot covers every tenant
in the project's embedded database and exposes separate conversation, turn, annotation and sub-agent
fact tables. Costs, reported and billable tokens, messages and turn duration are calculated once at
the turn grain and folded upward; the dashboard never combines a second statistics endpoint.

The route answers only a call the launcher signed for this instance with the `analytics` scope, so the
console reads it through the launcher's `/ragbits/api/agents/<name>/analytics/facts` — authenticated as
an operator there, signed onward from there. The project's own path refuses an unsigned call whatever
address it arrives from. A hand-deployed server holds no launcher key, so it can neither announce nor
serve it.

Changing the analytics response requires restarting both the launcher and its supervised projects:
the launcher serves the rebuilt dashboard bundle, while each project imports `rb2-analytics` at
process start. The dashboard rejects an older payload with a restart instruction rather than trying
to render missing fact tables.
