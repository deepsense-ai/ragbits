# Host plugins

A host application embedding the [chat widget](chat-widget.md) can extend it with its own
`ChatPlugin`s — the same shape a serve extension ships (see
[extension-shipped UI](../extensions-and-plugins/plugin-ui.md)); this page is about plugins the
*host* brings. A plugin extends up to three seams, each optional
(`frontend/packages/chat/src/plugins.ts`):

```ts
interface ChatPlugin {
    name: string                                      // the id ui.plugins enables it by
    events?: () => EventPlugin                        // fold half: reshape events into timeline items
    renderers?: AguiRenderers                         // render half: blocks[kind] / custom[eventName]
    Ui?: ComponentType<{ ctx: ChatPluginUiContext }>  // shell half: mounted inside the widget
}
```

## Two ways in

| Path | Selection |
| --- | --- |
| `registerChatPlugin(plugin)` before mounting | Enabled when the server's `ui.plugins` lists the name — the host makes the plugin *available*, the server decides *on*. |
| `<ChatWidget plugins={[...]}>` | Always on, no server opt-in. Pass a stable array (module constant or memo), not an inline literal. |

Collision rules: host (`plugins` prop) plugins win name collisions against registered ones;
across the merged render half, a later plugin wins per renderer key. A server name with no local
implementation warns once on the console and is otherwise ignored — the widget never breaks over
an unknown name.

## The render-only path (start here)

Most custom UI needs no fold change at all. An unknown `CUSTOM` event already survives the fold
as a visible generic item, and the renderer registry resolves
`blocks[kind]` → `custom[event name]` → built-in block → visible JSON fallback — so a
`custom['myapp.chart']` component gives that event a face whether or not anything folded it:

```tsx
registerChatPlugin({
    name: 'myapp',
    renderers: { custom: { 'myapp.chart': ChartCard } },
})
```

Unknown events never vanish; the fallback keeps them visible, which is also what makes
render-only plugins safe to ship incrementally.

## The fold half

An `EventPlugin` runs ahead of the built-in reducer, matched by `CUSTOM` event `name` or an
arbitrary `matches(event)` predicate; the **first** matching plugin reduces, so ordering is
significant and a plugin can shadow built-in handling (explicit fall-through via `reduceEntry`).
The core plan-tool fold always runs after application plugins — plan cards are base behavior,
not a plugin to enable.

**Replay is law:** a fold plugin's state must be derivable from the event log alone. Reaching
for external state would make replaying a conversation render something different from what the
user saw — the property the whole history system protects (see
[replay](../conversation-history/replay.md)).

## The shell half

`Ui` is mounted once per active plugin, inside the widget root, with a `ChatPluginUiContext`:

| Field | What it gives you |
| --- | --- |
| `apiUrl`, `authHeaders` | Where the API lives and the bearer headers (embedded mode) to spread into your own fetches. |
| `store`, `uiConfig`, `featureConfig` | The conversation store, the parsed config, and your own `features[name]` slice. |
| `variant`, `readOnly`, `sharedWithMe`, `openedConversation` | The state that gates affordances — e.g. keep owner-only UI off shared conversations. |
| `slots.headerActions`, `slots.sidebar` | Portal targets: buttons in the header's action row; a section at the foot of the sidebar rail, under the conversation list (render a plain element, not an `<aside>` — the rail owns the column). `null` while the slot isn't mounted — a portal into `null` renders nothing. |
| `setFeedback` | Thread a per-message thumbs seam (`FeedbackApi` + ratings maps) into the core timeline. Single-slot: last setter wins. |
| `onAuthError` | Route a 401 from your own calls into the widget's session-expired flow. |

Overlays (modals) need no slot — render them directly; the plugin subtree is scoped to the
widget root, so a modal covers the widget, never the host page. The bundled extensions are the
reference implementations: `packages/rb2-bugreports/src/rb2.bugreports/ui` (header button +
modal), `rb2-connections` (a section in the sidebar rail), `rb2-feedback` (state-only,
`setFeedback`).
