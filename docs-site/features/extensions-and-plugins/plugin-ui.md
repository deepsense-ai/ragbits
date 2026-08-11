# Plugin UI

An extension that has UI ships it **as source, inside its Python distribution** — a small npm
package `Extension.ui_dir` points at. Nothing is delivered to the browser at runtime: the
[deploy-time build](deploy-time-composition.md) compiles every installed extension's UI into the
app bundle, and the server enables it by id via `ui.plugins`. The feedback thumbs, the bug-report
modal, and the connections panel all ship this way.

(For extending the widget from a *host application* — your own JS, no Python involved — see
[host plugins](../embedding/host-plugins.md); it's the same `ChatPlugin` shape on a different
activation path.)

## The package

```
src/rb2/feedback/ui/
├── package.json          # @ragbits-ext/feedback — private, peer-deps only (react, @ragbits/*)
├── tsconfig.json         # jsx: react-jsx
└── src/index.tsx         # default-exports a ChatPlugin whose name === the extension id
```

The entry default-exports a `ChatPlugin` (`frontend/packages/chat/src/plugins.ts`) with three
optional seams:

| Seam | What it extends |
| --- | --- |
| `events` | The fold: an `EventPlugin` the store runs ahead of the built-in reducer. |
| `renderers` | The rendering: `blocks[kind]` overrides a built-in timeline block; `custom[eventName]` renders a `CUSTOM` event. |
| `Ui` | The shell: a component mounted inside the widget while the plugin is enabled. |

## The lowest-coupling path: render-only

An unknown `CUSTOM` event already survives the fold as a visible generic item, and the renderer
registry adapts it for a `custom[name]` renderer — so a plugin that only wants to give its
event a face needs **no fold change at all**. Emit `CUSTOM` events named under your extension id
(`example.chart`), ship `renderers: { custom: { 'example.chart': ChartCard } }`, done. Prefer
this for most extension UI.

## Fold plugins: replay is law

A fold plugin reshapes the event log into timeline items. Its state must be derivable from the
log alone — replaying a conversation must reproduce exactly what the user saw. First-match
dispatch: exactly one plugin handles a given event, ordering is significant, and a plugin that
wants fall-through calls `reduceEntry` explicitly.

## Shell UI: the `Ui` component

`Ui` receives a `ChatPluginUiContext` and renders whatever shell UI the feature needs — the
widget itself owns only the conversation:

| Context field | What it is |
| --- | --- |
| `apiUrl`, `authHeaders` | Where `/api/*` lives, and the bearer headers in embedded mode — build your clients from these. |
| `featureConfig` | Your `features[id]` payload from `/api/config`; `undefined` means the feature is off. |
| `store`, `uiConfig` | The chat store and the normalized UI config. |
| `readOnly`, `sharedWithMe` | Gate affordances: a shared conversation must not offer owner-only actions. |
| `openedConversation` | The conversation last opened from history — a fresh object per open, carrying the raw replay for seeding plugin state (e.g. stored ratings). |
| `slots.headerActions` | Portal target in the header's button row (the bug-report button lives here). |
| `slots.sidebar` | Portal target at the foot of the sidebar rail, beneath the conversation list (the connections panel). Render a plain element — the rail owns the column, its border and its scrolling. Null unless the full variant's rail is mounted and open. |
| `setFeedback` | Threads a per-message thumbs seam (`FeedbackApi` + ratings maps) into the core timeline. Single-slot; `undefined` clears it. |
| `onAuthError` | Route a rejected credential (401) into the widget's auth-expiry flow. |

Modals need no slot — `Ui` mounts inside the widget root, so a plugin renders overlays directly
and they stay scoped to the widget, never the host page.

## Rules

- `ChatPlugin.name` **is** the extension id — the server derives `ui.plugins` from the installed
  extensions that ship UI, so the name is generated wiring, not a hand-kept registry.
- Feature config gates rendering: parse `featureConfig` defensively and render nothing when the
  feature is off — an affordance whose endpoint doesn't exist is worse than no affordance.
- Reuse core library pieces (`HistoryClient`, `ConnectionsPanel`, the timeline's feedback seam)
  rather than duplicating them; the plugin owns *wiring and state*, not rendering primitives.
