# Server-driven UI

The frontend boots from one unauthenticated endpoint: `GET /api/config`. The server — not the
build — decides the UI shell: what the empty state says, which themes the switcher offers,
whether uploads are on, which features exist, and which frontend plugins are enabled. One built
bundle therefore serves many differently-configured deployments.

## What the `ui` section carries

Configured on the app (`rb2.create_app()` setters) and served verbatim under `ui`:

| Key | Setter | What the widget does with it |
| --- | --- | --- |
| `welcome.title` / `welcome.message` | `set_welcome()` | The empty-state header shown before the first message. |
| `conversation_starters` | `set_conversation_starters()` | Clickable prompt chips under the welcome message; empty keeps the app's defaults. |
| `themes.available` / `themes.default` | `set_themes()` | The switcher's cycle order and what a fresh browser starts on. |
| `supports_upload` | `set_uploads()` | Whether the composer offers a file picker. |
| `plugins` | *(derived — no setter)* | The enabled frontend plugins: the ids of installed serve extensions that ship UI. |

`ui.plugins` is deliberately not configurable by hand. The server derives it from the resolved
extension set (`Extension.ui_dir`), and the deploy-time build bakes exactly those plugin ids
into the bundle — so the enable list can never name code the bundle doesn't have. See
[extension-shipped UI](../extensions-and-plugins/plugin-ui.md).

## Siblings of `ui`

Three top-level sections ride the same response and are read independently, so none depends on
whether the app configured any `ui` at all:

- `authentication.enabled` — whether the full variant should sign-gate (see
  [browser authentication](../authentication-and-isolation/browser-authentication.md)).
- `features` — the raw map of installed serve extensions: **key presence per extension id is
  the feature flag**, the value is that extension's public config payload. The widget passes each
  plugin its own slice (`features[<id>]`); core never interprets the payloads.
- `connections.available` — the declared connection catalog (id, display name, description),
  used by the connections plugin to decide whether to offer its panel.

## Normalization and fallbacks

`fetchUiConfig` (`frontend/packages/agui/src/config.ts`) normalizes the payload into a `UiConfig`
— every field is optional server-side, and malformed values degrade to safe defaults rather than
blocking boot. A **404/410** resolves to `EMPTY_UI_CONFIG` (empty starters and features, no
plugins, auth off): the older-server answer. Anything else — a 5xx, CORS, a network failure —
**rejects and is retried** by the widget, because "is auth enabled" must not silently fail open.

Everything here is public capability data: `/api/config` is unauthenticated by design, so
feature payloads carry vocabulary and flags — never credentials or per-user state (per-user
connection status, for instance, comes from the authenticated `GET /api/connections` instead).
