# The chat widget

`ChatWidget` (`@ragbits/chat`) is the complete chat experience as one React component: timeline,
composer, history sidebar, share flow, sign-in gate. The standalone app
(`frontend/apps/chat`) is nothing but this component in its full-page variant; a host application
embeds the same component in a panel, a card, or the [popup](chat-popup.md). The widget owns only
the conversation itself — feature UI (thumbs, bug reports, connections) arrives through
[plugins](host-plugins.md).

## Variants

| | `variant="full"` (default) | `variant="embedded"` |
| --- | --- | --- |
| Sizing | Fills the viewport (`h-dvh`) | Fills whatever box the host gives it (`h-full`) |
| Chrome | Header with thread id, opt-in sidebar rail (conversations + plugin sections), theme switcher, protocol footer | Compact header, history as an overlay panel, no protocol chrome |
| Auth | Cookie session; `SignInGate` when the server has OAuth2 configured | `token` prop only — the widget never runs a login flow |
| Share links | Picks `?share=<token>` off its own URL | Never reads the host's URL; the host passes `shareToken` |

Both variants scroll their own container (never `window`) and theme their own subtree (never
`document.documentElement`), so any number of widgets can coexist in a host page without leaking
state into it.

## Props

| Prop | Meaning |
| --- | --- |
| `url` | The AG-UI run endpoint (`POST`, `text/event-stream`). Required. |
| `apiUrl` | Origin of the history/config API; defaults to `url` minus `/agui`. |
| `token` | Embed token for the embedded case — see [embedded-widget tokens](../authentication-and-isolation/embedded-widget-tokens.md). Sent as `Authorization: Bearer` on every request; also bypasses the sign-in gate. |
| `variant` | `full` (default) or `embedded`. |
| `title`, `subtitle`, `showHeader` | Header branding; defaults to the ragbits console wordmark. |
| `theme` | Force a theme (e.g. `deepsense-dark`); otherwise the server default from `/api/config`. |
| `themeSwitcher` | Offer the theme-cycling button. Default: only in the full variant. |
| `shareToken` | A conversation share token to open on mount — the embedded variant's entry point into sharing (the full variant ignores it and reads its own URL). |
| `onClose` | Renders an ✕ in the header — for dismissible hosts like the popup. |
| `onAuthError` | Fired once when the server rejects the embed token (HTTP 401, likely expired ~15 min) — re-mint and re-mount with a fresh `token`. |
| `plugins` | Host plugins, enabled unconditionally — see [host plugins](host-plugins.md). Pass a stable array, not an inline literal. |
| `className` | Extra classes on the widget root. |

## Boot: the config fetch

On mount the widget fetches `/api/config` (`fetchUiConfig` in `@ragbits/agui`) and holds a
loading state until it resolves — whether the full variant is auth-gated is exactly what's
unknown before then, so rendering early would risk flashing unauthenticated chrome.

- A **404/410** resolves to `EMPTY_UI_CONFIG` (an older server / nothing configured).
- Any other failure — network, CORS, a 5xx — **retries every 3 seconds** and warns on each
  attempt. A CORS-rejected origin looks exactly like a dead server from the page's side (the
  server even logs 200s), so the warning names `AGUI_ALLOWED_ORIGINS` as the usual fix.
- Once config arrives, the widget applies the server's welcome copy, starters, themes, and
  enabled plugins — see [server-driven UI](server-driven-ui.md). The conversation store is only
  swapped for a plugin-aware one while it is still empty; a conversation already in flight is
  never dropped.

## Authentication surfaces

Exactly two, mutually exclusive per instance:

- **Full variant:** the `session_id` cookie set by the server's OAuth2 flow. When
  `/api/config` reports auth enabled and no `token` was passed, the widget renders `SignInGate`.
- **Embedded variant:** the `token` prop. A 401 anywhere routes to a persistent
  "session expired" banner and fires `onAuthError` once — the widget cannot recover on its own;
  the host re-mints and re-mounts.

## Read-only and shared conversations

Opening a conversation from history or a share link sets two independent flags:

- `readOnly` — the caller may read but not continue (a `read`-permission share). No composer,
  and tool-confirmation buttons render disabled — clicking would `POST /agui` against the
  owner's conversation and be refused server-side.
- `sharedWithMe` — the conversation belongs to someone else. A `write` grantee can reply
  (`readOnly: false`) but owner-only affordances — rename, delete, plugin-owned ratings — stay
  off, and a notice above the composer says replies are visible to everyone with access.

## Divergence recovery

After a transport error mid-stream, the client can hold deltas the server never persisted. The
widget watches for this and offers a reload prompt that re-reads the server's log — the same
refetch-and-rebuild as opening the conversation from the sidebar, deliberately not a second
reload mechanism.
