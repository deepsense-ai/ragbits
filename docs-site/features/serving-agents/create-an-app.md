# Create an app

`rb2.create_app()` builds a `RagbitsApp`: your agents, the UI configuration the frontend reads
from `GET /api/config`, and the server that exposes both. It is the primary way to build a
ragbits server — the older process-global `@rb2.init_agent` + `rb2.run()` flow still works,
but everything below is per-app, with no global registry.

```python
import rb2

app = rb2.create_app()


@app.agent(name="flight_search")
async def flight_search(
    user_input, agui_history, agent_history, user_context, settings
): ...  # yield framework-native events


app.set_welcome(title="Where to next?", message="Ask about flights and fares.")
app.set_conversation_starters(["Find me a flight to Tokyo", "Plan a weekend in Rome"])
app.set_themes(["deepsense", "deepsense-dark", "default"], default="ragbits")

app.run()
```

## Registering agents

`@app.agent` registers an agent function on this app — usable bare or with arguments
(`@app.agent(name="...", framework="...")`). The name defaults to the function's name and must be
unique per app; the `framework` (default `pydantic_ai`) selects which adapter distribution serves
the function. See [Agent functions and adapters](agent-functions-and-adapters.md) for the
function contract and how a conversation is pinned to one SDK.

## The configuration surface

All setters return the app, so they chain. `create_app()` also accepts the welcome/starters/
themes values as keyword arguments.

| Setter | What it configures |
| --- | --- |
| `set_welcome(title=, message=)` | The empty-state header shown before the first message |
| `set_conversation_starters([...])` | Clickable prompt chips under the welcome message; empty keeps the frontend's own defaults |
| `set_themes([...], default=)` | The theme switcher's cycle order and what a fresh browser starts on. Validates non-empty and that `default` is in the list |
| `set_uploads(True)` | The composer's file picker. Off by default; when on, `/api/config` reports `supports_upload: true` and uploaded files ride the trailing user message as native AG-UI multimodal content |
| `set_frontend(dist)` | Serve a built frontend (a Vite `dist/`) from this server, same-origin, behind every API route. Off by default — without it the server is API-only and the UI runs wherever it likes, cross-origin. Validated at boot, not at call time: a missing build fails `fastapi()` loudly |
| `use(google_oauth(AuthConfig(...)))` | Explicit auth configuration, instead of the env-var autodetection (`GOOGLE_CLIENT_ID`/`GOOGLE_CLIENT_SECRET`/`BASE_URL`). Sign-in is a serve extension, configured like any other. See [Browser authentication](../authentication-and-isolation/browser-authentication.md) |
| `set_epilogue(*producers, classify_inline=, budget_s=)` | Post-turn follow-up events appended to the response stream — see [Turn epilogue](turn-epilogue.md) |
| `use(extension)` / `disable(id)` | Add a parameterized serve extension, or turn an installed one off for this app — see [Serve extensions](../extensions-and-plugins/serve-extensions.md) |

There is deliberately **no** `set_plugins`: which frontend plugins are enabled is not
hand-configured. It is derived from the installed extensions that ship UI (below).

## Serving

- `app.fastapi(**overrides)` returns the FastAPI application. This is where boot happens:
  installed serve extensions are discovered and resolved (`use()` overrides win, `disable()` and
  `RAGBITS_DISABLE_EXTENSIONS` drop), each extension's `configure` hook gets the app for
  validation, and the frontend build — if one is mounted — is checked against the extension set.
- `app.run(host=None, port=None, uds=None)` serves with uvicorn. Explicit arguments win over the
  environment; otherwise `AGUI_HOST` (default `127.0.0.1`), `AGUI_PORT` (default `8100`), or —
  when set — `AGUI_UDS` binds a unix socket instead of a TCP port (this is how the launcher runs
  agents over its unix-socket transport).

## What `GET /api/config` serves

The frontend boots from this one **unauthenticated** endpoint — nothing here may be a secret or
user-specific. The payload's top-level keys:

| Key | Contents |
| --- | --- |
| `ui` | The setters above, verbatim: `welcome`, `conversation_starters`, `themes.available` / `themes.default`, `supports_upload` — plus `ui.plugins` (below) |
| `features` | One key per enabled serve extension: `features[id]` is the extension's `config()` payload (`{}` when it declares none). Key presence is the feature flag. Snapshotted once at app build, not evaluated per request |
| `ui.plugins` | **Derived**, never hand-authored: the ids of enabled extensions that ship UI (`Extension.ui_dir`). The frontend enables exactly these compiled-in plugins |
| `authentication` | Whether OAuth2 sign-in is configured, and with which provider |
| `connections` | The declared connection catalog (id/name/description only — per-user status is a separate, authenticated endpoint) |
| `supports_upload`, `conversation_history`, `show_usage` | Frontend capability flags |

## Related pages

- [Agent functions and adapters](agent-functions-and-adapters.md) — the function contract and the SDK seam.
- [Run and deploy](run-and-deploy.md) — environment variables, the embedded database file, and serving the built frontend.
- [Serve extensions](../extensions-and-plugins/serve-extensions.md) — what installed features contribute.
