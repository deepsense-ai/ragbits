# Branded starter

The project `ragbits init --framework pydantic_ai` generates, made to look like a product through
configuration alone — for a fictional company, Acme. It is the smallest application that sets
every part of the chat shell a deployment usually wants to own, and nothing else:

| What | Where it is set |
| --- | --- |
| Model | `Config.model` in `config.py`, overridden by `PYDANTIC_AI_MODEL` in `.env`; `test` is Pydantic AI's offline model |
| Header title | `WebChannel.set_title("Acme Helpdesk")` |
| Logo | `brand/logo.svg`, served by `app.mount_static("/brand", ...)` and named by `set_logo("brand/logo.svg")` |
| Theme | `app.add_theme(Extension("acme", theme=Theme(...)))`, offered by `set_themes(["acme-dark", "acme", "acme-system", "deepsense"], default="acme-dark")` — the admin console wears it too ([Themes](../../docs/concepts/themes.md)) |
| Welcome text | `Welcome.title` / `Welcome.message` in `config.py`, handed to `set_welcome(...)` |
| Conversation starters | `Welcome.conversation_starters` in `config.py`, handed to `set_conversation_starters(...)` |

The chat UI is the shared host app (`channels/web/apps/chat`) the launcher builds and hands to every
project as `RAGBITS_FRONTEND_DIST`; this directory holds no frontend code. Every value above reaches it
through `GET /api/config`.

## Run it

```bash
mise run dev branded_starter                      # behind the launcher, with the chat UI
PYDANTIC_AI_MODEL=test mise run dev branded_starter   # the same, with no model key
```

## Optional integrations

The example installs and configures none, and runs without any. Each is added to `server.py` with
an API that exists today:

- **Sign-in** — the launcher signs browsers in by default; an application login hook is
  `app.configure([auth(...)])` from `rb2-auth`. See [Sign users in](../../docs.old/how-to/auth/sign_users_in.md).
- **Permissions** — `rb2.permissions.register(app, scopes=[...], roles={...})`. See
  [Gate routes and tools on scopes](../../docs.old/how-to/auth/gate_routes_and_tools_on_scopes.md).
- **Connections** — `conns = connections()`, `conns.add(...)`, `app.configure([conns])`. See
  [Declare a connection](../../docs.old/how-to/connections/declare_a_connection.md).

`tests/test_scaffold_projects.py` boots this example with every optional extension disabled and no
model key, and checks what it publishes to the UI.
