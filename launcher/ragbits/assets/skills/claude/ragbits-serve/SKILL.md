---
name: ragbits-serve
description: The ragbits serving shell — RagbitsApp configuration surface (title, welcome, starters, themes, uploads, frontend), serve extensions (use/disable, installing feature packages), connections and connected tools, and how the launcher runs the server. Use when changing server.py or wiring features.
---

# Configuring the serving shell

`server.py` builds one `RagbitsApp`:

```python
import rb2

app = rb2.create_app()
```

## UI configuration

The UI is the web channel's (ADR 0168), and no channel is on by default: the main file adds it,
then reaches it again with `app.channel("web")`. Each setter returns the channel, so they chain:

```python
import os

from rb2.web import WebChannel

app.add_channel(
    WebChannel()
    .set_frontend(os.environ.get("RAGBITS_FRONTEND_DIST"))  # the launcher's built chat UI
    .set_title("Travel")
    .set_welcome(title="Where to next?")
)
app.channel("web").set_conversation_starters(["Find me a flight to Tokyo"])
```

An app that adds no channel still serves `POST /agui` (the common AG-UI interface) and answers `/`
with a welcome screen explaining how to add one.

- `set_title(title)` — what the chat header calls this deployment. Unset, it is the name the
  launcher serves the agent under.
- `set_logo(url)` — the product mark beside the title; relative URLs resolve against the agent's
  root, so serve the file with `app.mount_static("/brand", "brand")` and pass `"brand/logo.svg"`.
- `set_welcome(title=..., message=...)` — empty-state header.
- `set_conversation_starters([...])` — clickable prompt chips.
- `set_themes([...], default=...)` — the switcher's cycle order and the default.
- `set_frontend(dist_dir)` — serve a built chat UI same-origin; `None` is headless. The launcher's
  `RAGBITS_FRONTEND_DIST` reaches it only when the main file passes it, as above.
Uploads and the console link stay on the app — uploads because the server enforces them on every
turn, whichever channel started it, and the console because it is the launcher's, a surface beside
every channel (ADR 0196):

- `app.set_console_url(url)` — where the admin console lives; the web channel publishes it as the
  widget's *Admin console* link. Defaults to the launcher's `/admin/` on the same server; `None`
  turns the link off.

- `app.set_uploads(True, max_bytes=..., max_count=..., max_total_bytes=..., allowed_mime_types=[...])`
  — the composer's attach button and the caps the server enforces on one message (ADR 0102);
  files ride the trailing user message as native multimodal content (ADR 0011).

That is the whole setter surface. There is deliberately **no** `set_plugins`: which frontend
plugins load is derived from the installed extensions that ship UI (ADR 0021).

## Serve extensions (features as packages)

Optional features are separate distributions discovered at boot via the `rb2.extensions` entry
point group. `uv add <name>` IS the on-switch — no code, no flag:

- `rb2-feedback` — thumbs + reasons on messages; replay carries them.
- `rb2-bugreports` — user-filed bug reports with a flood guard.
- `rb2-otel` — OTel/Langfuse turn spans (set `OTEL_ENABLED`).

A scaffolded project's `pyproject.toml` already says where every first-party distribution
resolves from — the site's wheel index (`[[tool.uv.index]]` named `ragbits`), or a
`[tool.uv.sources]` entry per package when it was made inside a ragbits checkout — so `uv add` just
works. The `ragbits-install-extension` skill walks through finding and installing one.

Parameterized features hand the app a config object: `app.use(some_feature(...))`. Turn one off
with `app.disable("<id>")` or the `RAGBITS_DISABLE_EXTENSIONS` env (comma-separated ids).

## Connections (user-connected capabilities)

Connections live in `rb2-connections` (`uv add rb2-connections`), not on the app:

```python
from rb2.connections import GOOGLE, OAuth2Resolver, connections


class GoogleCalendarTools:
    def __init__(self, access_token: str): ...
    async def create_event(self, summary: str, date: str) -> str: ...


conns = connections()
conns.add(
    "google-calendar",
    display_name="Google Calendar",
    resolver=OAuth2Resolver(provider=GOOGLE, scopes=[...], scope_kind="user"),
)
conns.tools("google-calendar")(GoogleCalendarTools)
app.use(conns)
```

Every public `async def` instance method becomes an agent tool once the user connects. Parameter
annotations must be primitives / `list[...]` / `Literal[...]` (no `dict`). Boot validates every
tool class and refuses to start on a broken one.

## Running

- Standalone: `uv run server.py` (port from `AGUI_PORT`, default 8100).
- Supervised: `ragbits up` (the launcher sets the port, captures logs, proxies at
  `/{agent}/...`, and tears the process group down on stop).
- Storage is an embedded database file (no services to start); `RAGBITS_AUTH_DISABLED=1` is local-dev only
  — with a non-localhost `http://` `BASE_URL` it is a boot error, not a warning.
