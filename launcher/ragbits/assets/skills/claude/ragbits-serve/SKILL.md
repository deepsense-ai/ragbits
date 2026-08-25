---
name: ragbits-serve
description: The ragbits serving shell — RagbitsApp configuration surface (set_welcome, starters, themes, plugins, uploads, frontend), serve extensions (use/disable, installing feature packages), connections and connected tools, and how the launcher runs the server. Use when changing server.py or wiring features.
---

# Configuring the serving shell

`server.py` builds one `RagbitsApp`:

```python
import rb2

app = rb2.create_app()
```

## UI configuration

- `app.set_welcome(title=..., message=...)` — empty-state header.
- `app.set_conversation_starters([...])` — clickable prompt chips.
- `app.set_themes([...], default=...)`, `app.set_plugins([...])` (frontend event plugins, e.g.
  `plan_tool`), `app.set_uploads(True)` (attach button; files ride the user message).
- `app.set_frontend(dist_dir)` — serve a built chat UI same-origin.

## Serve extensions (features as packages)

Optional features are separate distributions discovered at boot via the `rb2.extensions` entry
point group. Installing the package IS the on-switch:

- `rb2-feedback` — thumbs + reasons on messages; replay carries them.
- `rb2-bugreports` — user-filed bug reports with a flood guard.
- `rb2-otel` — OTel/Langfuse turn spans (set `OTEL_ENABLED`).

Parameterized features hand the app a config object: `app.use(some_feature(...))`. Turn one off
with `app.disable("<id>")` or the `RAGBITS_DISABLE_EXTENSIONS` env (comma-separated ids).

## Connections (user-connected capabilities)

```python
app.add_connection(
    "google-calendar",
    display_name="Google Calendar",
    resolver=OAuth2Resolver(provider=GOOGLE, scopes=[...], scope_kind="user"),
)


@app.connection_tools("google-calendar")
class GoogleCalendarTools:
    def __init__(self, access_token: str): ...
    async def create_event(self, summary: str, date: str) -> str: ...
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
