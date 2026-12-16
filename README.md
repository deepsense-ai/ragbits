# ragbits — serve agents over AG-UI, with one frontend

Agents are written with different SDKs (Pydantic AI, Claude Agent SDK, OpenAI Agents); **ragbits**
puts them all behind one wire contract — the
[AG-UI protocol](https://github.com/ag-ui-protocol/ag-ui) over SSE — and one AG-UI-native React
frontend that folds the event stream straight into the rendered conversation. The recorded
conversation is the source of truth: replaying its event log reconstructs exactly what the user
saw, while each agent's own memory is kept separately and opaquely.

Three layers:

| Layer | Where | What it is |
| --- | --- | --- |
| **Launcher** | `launcher/ragbits` | A Rust CLI that runs one project per deployment, supervises its server processes, reverse-proxies them at the launcher's root (SSE-safe, cancellation-propagating), and serves an admin dashboard. |
| **Serving core + extensions** | `core/rb2`, `extensions/` | `rb2.create_app()`: agent registration behind the adapter seam, conversation history in an embedded redb database file (via the `rb2-db` wheel), and installable features (sign-in, feedback, bug reports, connections, OpenTelemetry, annotations) as `rb2.extensions` distributions — each with its own combination of server features, chat UI and launcher panel. |
| **Frontend** | `channels/web/` | npm workspace: `@ragbits/agui` (protocol core + pure fold), `@ragbits/agui-react` (timeline components), `@ragbits/chat` (the embeddable `ChatWidget`/`ChatPopup`), and the stock chat app, which loads web surfaces from installed wheels or a static build. |

(Brand strings centralize in `rb2/_brand.py` and `launcher/ragbits/src/brand.rs`.)

## Deployment isolation

One Rust launcher deployment owns **one project** (which can contain multiple agent definitions).
Additional projects run in separate deployments.

The default launcher home is `.ragbits/` in the nearest project directory, discovered from an existing
`ragbits.toml`, `.ragbits/`, `pyproject.toml`, `server.py`, `Cargo.toml`, or Git root. Commands from
subdirectories use the same home. Without a project marker, the current directory is used.
`RAGBITS_HOME` explicitly overrides this location. Registry, logs, credentials, signing keys, and
daemon PID files all stay under that deployment home. The old user-wide ragbits directory is no
longer read implicitly.

A directory with a `server.py` needs no configuration: `ragbits up` names the project after its
`pyproject.toml` (or the directory), runs `uv run server.py`, loads `.env` when there is one,
echoes the app's log and prints where the chat and the console are.

```sh
cd /path/to/support-project
ragbits up
```

Anything else — another `command`, a socket, console sign-in — goes in a checked-in `ragbits.toml`
beside the code, found without `RAGBITS_CONFIG`
:

```toml
[project]
command = ["uv", "run", "python", "-m", "support.app"]
```

On a shared host, give each deployment a different `[server] port` in its `ragbits.toml`
(the default is 8000). Local commands verify deployment identity before sending credentials or
mutations; an occupied port belonging to another deployment is refused. Local project processes
listen on loopback TCP (`[project] port`, default 8101); only children owned by this launcher are
routed or treated as healthy. `[project] socket` moves a project onto a Unix socket instead, which
rules out revision replicas, since each needs its own port.

For containers, mount a separate `RAGBITS_HOME` volume per project. For Kubernetes, use a separate
namespace and execution-provider deployment per project; do not point independent launchers at
one provider's workload namespace. An explicit external record store, blob directory or other
storage also needs a separate location per deployment.

## Quick start

```bash
mise r examples:pydantic-travel   # flight-search agent (Pydantic AI) + chat frontend
mise r examples:openai-travel     # the same agent on the OpenAI Agents SDK
mise r examples:claude-travel     # the same agent on the Claude Agent SDK
mise r examples:agui-components   # AG-UI mock server + the event-browser catalog
mise r examples                   # pick one interactively
```

No database service to start: each agent server stores its state in an embedded redb file
(`./.ragbits/ragbits.redb` in dev), created and migrated automatically on first run.

For a remotely reachable launcher, put login at an authenticating edge (Kubernetes ingress,
oauth2-proxy/Auth0) and configure the edge-identity plugin. Ragbits refuses a remote bind without it:

```toml
[server]
bind = "0.0.0.0"
port = 8000
public_url = "https://ragbits.example.com"

[server.admin_auth]
plugin = "proxy_headers"
user_header = "x-auth-request-email"
name_header = "x-auth-request-user"
roles_header = "x-ragbits-roles"
admin_role = "admin"
trusted_proxies = ["10.0.0.0/8"] # narrow this to the ingress network: any host in it can act as
                                  # an Administrator and deploy an image (the launcher builds nothing)
```

The edge must strip client-supplied identity headers before injecting its own, and
`trusted_proxies` is a security boundary rather than a convenience: every host in that range can
assert an operator identity. The React operator console is at `/admin/`: the project's
console, with its user and role management.

If an operator's credentials are stolen, you do not have to wait for the identity provider. From a
shell on the launcher's own host, `ragbits revoke <subject>` denies that subject immediately —
every session they hold, on every device. Deliberately unavailable through the
remote API, because a remote administrator is exactly who might be holding the stolen credential.

Projects run through one **execution provider** (`contract/execution-provider/v1.md`). The default
runs each project as a child process of the launcher; a `[provider]` section points the launcher at
a provider service instead — anything speaking the contract:

```toml
[provider]
kind = "remote"
url = "https://ragbits-provider.internal"   # https off loopback, or `insecure = true` for dev
# credential = "Bearer ..."               # prefer RAGBITS_PROVIDER_CREDENTIAL in the environment

[provider.timeouts]   # every field optional; cluster-scale defaults
reachability_ms = 1000   # pre-connect probe per candidate instance
health_ms = 5000         # one /health request
startup_s = 600          # how long a newly applied project has to converge
request_s = 15           # one control-plane call to the provider
```

The launcher reads `get_info` once at boot and refuses to start on a contract-version mismatch or
an unreachable provider. A registration's `config` is validated against the provider's published
schema before the call and forwarded verbatim; the launcher never interprets it.

Then open <http://localhost:5173> and type a message — try keywords like *image*, *think*,
*plan*, *confirm*, *escalate* or *demo*.

## Install a chat extension

In a running launcher project, run `uv add rb2-feedback`, then `ragbits stop && ragbits start`.
Reload the chat and send a message to see the feedback controls. The stock chat loads the UI
from the wheel on the same origin. This needs no Node installation or frontend rebuild.
Extensions can also supply a sandboxed HTML panel under **Configuration → Plugins** in the launcher.

See [installing extensions](website/pages/extensions.md#install),
[building a web surface](website/pages/chat-plugins.md#package-ui) and
[embedding the widget](website/pages/embed.md#extension-plugins).

## Layout

| Path | What it is |
| --- | --- |
| `launcher/ragbits/` | The launcher (Rust). `launcher/console/` is its operator console (own npm workspace, compiled into the binary). |
| `core/rb2/` | The core: `rb2.serve` (AG-UI server, extension seam), `rb2.history` (multi-SDK persistence), `rb2.ext.identity` (who a request is for, behind a provider seam). |
| `core/rb2-db/` | The core's storage seam: the `rb2-db` wheel (redb behind PyO3). |
| `adapters/rb2-adapters-*/` | One adapter distribution per agent SDK (`pydantic_ai`, `claude_agent`, `openai_agents`, `ragbits`, `pi`, `langgraph`). |
| `extensions/rb2-*/` | Installable extensions, one per distribution, and the providers that plug into them (`rb2-auth-github` beside `rb2-auth`). UI-shipping ones carry their frontend plugin under `src/rb2/*/ui/`. See [Integration kinds](website/pages/docs.md). |
| `channels/` | Channels: `channels/web/` is the web channel's frontend workspace ([channels/web/README.md](channels/web/README.md)), `channels/rb2-slack/` the Slack channel. |
| `examples/` | Runnable agents: the travel agent on several SDKs, classification demos, a multi-agent concierge. |
| `website/` | **The documentation** — the public site: one Markdown page per topic in `website/pages/`, built by `bin/build_website.py`. |
| `CONTEXT-MAP.md`, `*/CONTEXT.md` | **Vocabulary** — the six bounded contexts and one glossary per context, next to its code. |

## Documentation

- **[website/](website/README.md)** — the documentation: the overview and its integration kinds,
  guides, channels, one page per extension, tutorials and the operator's pages
  (`mise run website`, then http://localhost:8400/).
- **[CONTEXT-MAP.md](CONTEXT-MAP.md)** — the bounded contexts and the words that change meaning
  across a line; each context's `CONTEXT.md` is its glossary.

## Tests

```bash
uv run pytest tests/              # Python (storage is a temp redb file — no services needed)
cd channels/web && npm test           # frontend (vitest)
cargo test -p ragbits               # launcher
```
