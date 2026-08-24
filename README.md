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
| **Launcher** | `crates/ragbits` | A Rust CLI that registers agent projects, supervises their server processes, reverse-proxies them at `/{agent}/…` (SSE-safe, cancellation-propagating), and serves an admin dashboard. |
| **Serving core + extensions** | `packages/ragbits*` | `rb2.create_app()`: agent registration behind the adapter seam, conversation history in an embedded redb database file (via the `rb2-db` wheel), and installable features (sign-in, feedback, bug reports, connections, OpenTelemetry, annotations) as `rb2.extensions` distributions — each shipping its server half *and* its frontend plugin as one package. |
| **Frontend** | `frontend/` | npm workspace: `@ragbits/agui` (protocol core + pure fold), `@ragbits/agui-react` (timeline components), `@ragbits/chat` (the embeddable `ChatWidget`/`ChatPopup`), and the stock chat app composed from the installed extensions at build time (`ragbits-ui build`). |

("ragbits" is the working codename; brand strings centralize in `rb2/_brand.py` and
`crates/ragbits/src/brand.rs`.)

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
assert an operator identity. The React operator console is at `/ragbits/admin/`; its project cards
include per-project user and role management.

If an operator's credentials are stolen, you do not have to wait for the identity provider. From a
shell on the launcher's own host, `ragbits revoke <subject>` denies that subject immediately —
every session they hold, on every device (@nb/adr/0040). Deliberately unavailable through the
remote API, because a remote administrator is exactly who might be holding the stolen credential.

Projects run through one **execution provider** (`contract/execution-provider/v1.md`). The default
runs each project as a child process of the launcher; a `[provider]` section points the launcher at
a provider service instead — Kubernetes, or anything else speaking the contract:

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

## Layout

| Path | What it is |
| --- | --- |
| `crates/ragbits/` | The launcher (Cargo workspace). |
| `packages/ragbits/` | The core: `rb2.serve` (AG-UI server, extension seam), `rb2.history` (multi-SDK persistence), `ragbits.identity` (who a request is for, behind a provider seam). |
| `packages/ragbits-adapters-*/` | One adapter distribution per agent SDK (`pydantic_ai`, `claude_agent`, `openai_agents`). |
| `packages/ragbits-{auth,feedback,bugreports,connections,otel,annotations}/` | Installable serve extensions — `rb2-auth` (Google OAuth2 sign-in) among them, not beside them: core owns the identity *seam* (`ragbits.identity`) and depends on no auth package (@nb/adr/0045). UI-shipping ones carry their frontend plugin under `src/*/ui/`. |
| `frontend/` | The AG-UI-native frontend workspace ([frontend/README.md](frontend/README.md)). |
| `examples/` | Runnable agents: the travel agent on three SDKs, classification demos, a multi-agent concierge. |
| `docs-site/` | **User documentation** — per-feature docs + glossary ([docs-site/README.md](docs-site/README.md)). |
| `docs/` | The AG-UI demo guide, the plugin-system overview, and historical design pages. |
| `noboard/` | Development documentation: ADRs, devlogs, tasks, domain glossaries (managed by the `noboard` CLI). |

## Documentation

- **[docs-site/README.md](docs-site/README.md)** — the documentation index: serving agents, the
  launcher, extensions & plugins, embedding the widget, history, sharing, auth, connections,
  observability, annotations.
- **[docs/plugin-system.md](docs/plugin-system.md)** — the plugin system in one page: one
  extension identity, UI shipped as source, composed at deploy time.
- **[docs/ag-ui.md](docs/ag-ui.md)** — the demo guide: architecture, scenario table, the
  `ragbits.*` custom events, a no-UI smoke test.
- **`noboard/`** — why things are the way they are: the constitution, ADRs, devlogs
  (`noboard browse`).

## Tests

```bash
uv run pytest tests/              # Python (storage is a temp redb file — no services needed)
cd frontend && npm test           # frontend (vitest)
cargo test -p ragbits               # launcher
```
