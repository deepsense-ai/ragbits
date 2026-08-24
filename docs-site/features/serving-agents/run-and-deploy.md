# Run and deploy

A ragbits server is one process: your app, its enabled extensions, and — optionally — the built
chat frontend served same-origin. Everything it needs from the environment is listed below;
`.env` at the repo root is loaded automatically (existing environment variables win).

## Running locally

The server persists to an embedded database file — no database service to start; the file is
created and its schema applied automatically on first run (`./.ragbits/ragbits.redb` for a bare run;
the launcher points the server at a per-agent state dir instead):

```bash
python server.py              # your app: app.run() → uvicorn on 127.0.0.1:8100
```

`app.run()` accepts `host` / `port` / `uds` overrides; without them the `AGUI_*` variables below
apply. `python -m rb2.serve` runs the default demo app the same way. For supervising several
agents behind one origin — path-prefix routing, per-agent processes, an admin dashboard — use the
launcher instead: [Serve, proxy, and admin](../launcher/serve-proxy-and-admin.md).

## Environment surface

| Variable | Default | Meaning |
| --- | --- | --- |
| `AGUI_HOST` / `AGUI_PORT` | `127.0.0.1` / `8100` | TCP bind |
| `AGUI_UDS` | unset | Bind a unix socket instead of host/port (the launcher sets this for socket-transport agents) |
| `AGUI_AGENT` | unset | Which registered agent serves a new conversation when the request doesn't pick one |
| `AGUI_ALLOWED_ORIGINS` | `http://localhost:5173,http://localhost:5175` | CORS origins allowed to send credentials. The default covers the repo's dev servers; leaving it unset in production logs a loud warning — set it to your real frontend origin(s). A rejected preflight is invisible to the page, so misconfiguration looks like "the widget never gets an answer" |
| `RAGBITS_FRONTEND_DIST` | unset | A built chat UI to mount when the app never called `set_frontend` (the launcher injects this). A path with no `index.html` is ignored with a warning rather than failing boot |
| `RAGBITS_DISABLE_EXTENSIONS` | unset | Comma-separated extension ids to drop for this process — the operator's knob for `app.disable()` |
| `RAGBITS_AUTH_DISABLED` | unset | Dev escape hatch: `/agui` and history endpoints accept unauthenticated requests as a synthetic `anonymous` principal. Warned loudly at boot, and a **boot error** if `BASE_URL` is a non-localhost `http://` origin — that combination is a reachable deployment served as an administrator. Never run production like this |
| `RAGBITS_MAX_REQUEST_BYTES` | 40 MiB | Hard cap on a `POST /agui` body (sized for the 25 MB attachment budget as base64) |
| `RAGBITS_TENANT_ID` | `demo-tenant` | The tenant this process serves — see [Tenant and owner isolation](../authentication-and-isolation/tenant-and-owner-isolation.md) |
| `RAGBITS_DB_PATH` | unset | Explicit path to the embedded database file (overrides everything) |
| `RAGBITS_STATE_DIR` | unset | Per-agent state dir (the launcher sets this); the database lives at `$RAGBITS_STATE_DIR/ragbits.redb`. With neither set, a bare run uses `./.ragbits/ragbits.redb` |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` / `BASE_URL` | unset | Auto-configures OAuth2 sign-in when the app never passed a config to `app.use(google_oauth(...))` |

Malformed integer overrides are ignored with a warning naming the variable — a typo configures
the default, never something else silently.

## Serving the built frontend

Mounting a frontend (`set_frontend(dist)` in code, or the injected `RAGBITS_FRONTEND_DIST`) serves
the chat UI same-origin behind every API route: the UI, the OAuth2 callback's session cookie,
and every credentialed fetch share one host, so cookie sign-in needs no cross-origin
arrangements. API-only is the default — the UI can equally run on a dev server or CDN
cross-origin (mind `AGUI_ALLOWED_ORIGINS`).

Two boot-time checks protect the mount:

- **A build must exist.** `set_frontend` with no `index.html` fails `fastapi()` loudly, naming
  the fix. (The env-injected path only warns and serves API-only — the variable is written by
  the launcher, not the app author, so a stale build must not take the API down.)
- **The build must match the extensions.** A dist built by `ragbits-ui build` carries
  `ragbits-ui.json`, naming the extension UIs compiled into it. Boot verifies every enabled
  extension that ships UI is in that manifest; a miss is a boot failure telling you to rebuild.
  A dist with *extra* UIs is fine (they're simply not enabled), and a manifest-less legacy dist
  warns instead of failing. See
  [Frontend plugins](../extensions-and-plugins/plugin-ui.md).

Changing the installed extension set therefore has a deploy step: `ragbits-ui build` composes and
builds the bundle from whatever is installed. Disabling an extension needs no rebuild — the
bundle is a superset by design, and `ui.plugins` (derived per server) is what enables UI.

## What a deployment looks like

1. Install your app and its feature extensions (`pip install ragbits rb2-feedback ...`) —
   installation is activation.
2. `ragbits-ui build` — compose the frontend bundle from the installed set.
3. Configure the table above (at minimum: DSN, `RAGBITS_TENANT_ID`, `AGUI_ALLOWED_ORIGINS` or the
   same-origin mount, and real auth).
4. `app.run()` behind your process supervisor — or register the agent with the launcher, which
   owns steps 3–4 per agent: [Serve, proxy, and admin](../launcher/serve-proxy-and-admin.md).
