# ragbits AG-UI frontend

An AG-UI-native React frontend: the UI renders protocol events directly — there is no
`ChatResponse` mapping layer. A conversation is a pure fold over an event log (see
[ADR 0003](../../docs/adr/0003-the-browser-is-a-pure-fold-of-the-event-log.md)).

## Layout

| Path                  | Package               | What it is                                                                 |
| --------------------- | --------------------- | -------------------------------------------------------------------------- |
| `packages/agui`       | `@ragbits/agui`       | Framework-free protocol core: event types, SSE transport, the `foldLog` reducer, the batching `ChatStore`, and recorded fixtures. |
| `packages/agui-react` | `@ragbits/agui-react` | Pure React components (timeline blocks + one card per event type), hooks, and the shared theme tokens. |
| `apps/admin` | `admin` | React operator console served by the Rust launcher at `/ragbits/admin/`. |
| `packages/chat`       | `@ragbits/chat`       | The complete chat experience as an embeddable widget: `ChatWidget` (full-page or embedded variant) and `ChatPopup` (messenger-style floating launcher). |
| `apps/chat`           | `chat`                | The standalone chat app — `ChatWidget` in its full-page variant (dev server on :5173). |
| `apps/embed-demo`     | `embed-demo`          | A fake host app showcasing the embedded variants: docked sidebar panel + messenger popup (dev server on :5175). |
| `apps/event-browser`  | `event-browser`       | The protocol catalog: every event type with wire payload + rendered card, and replayable scenario logs (dev server on :5174). |

Apps import package *sources* via Vite aliases — there is no package build step before `dev`.

## Run

```bash
npm install

npm run dev:chat      # chat → http://localhost:5173  (expects the AG-UI server on :8100)
npm run dev:browser   # event browser → http://localhost:5174  (fully static, no backend)
npm run dev:embed     # embedding demo → http://localhost:5175  (expects the AG-UI server on :8100)

npm test              # vitest: reducer, SSE parser, store batching, component catalog
npm run typecheck
npm run build         # production builds of both apps → apps/*/dist
```

The chat posts to `VITE_AGUI_URL` (default `http://localhost:8100/agui`); see
`apps/chat/.env.example`. Start the demo backend with
`cd ../examples/agui-components/server && uv run uvicorn server:app --reload --port 8100`.

## Embedding the chat

The whole chat experience lives in `@ragbits/chat` and renders in two variants:

```tsx
// Standalone, fills the viewport (what apps/chat ships):
<ChatWidget url="http://localhost:8100/agui" variant="full" />

// Inside any host-sized box — a sidebar, a drawer, a dashboard card:
<aside className="w-96">
    <ChatWidget url={AGUI_URL} variant="embedded" title="assistant" />
</aside>

// Messenger-style floating popup pinned to a viewport corner:
<ChatPopup url={AGUI_URL} position="bottom-right" />
```

The widget scrolls its own container (never `window`) and applies themes to its own
subtree (never `document.documentElement`), so multiple independent instances can
coexist on one page. The embedded variant drops the history sidebar and protocol
chrome and compacts the header; `showHeader={false}` removes the header entirely.
Hosts using Tailwind must add `@source '<path>/packages/chat/src'` (and the
`agui-react` source) so the widget's utility classes are generated — see
`apps/embed-demo/src/index.css`. `apps/embed-demo` is a working demo of both embedded
variants inside a fake host app. Run it with `npm run dev:embed` here, against any AG-UI
backend on :8100 — `mise r examples:agui-components` starts the mock server, or use a travel
example's own server.

## Architecture in one paragraph

`ChatStore` appends entries to a log; `foldLog` (pure, deterministic, immutable) folds the log
into a `Conversation` of timeline items; `ConversationView` renders the items with one
memoized pure component per item kind. Wire events are buffered and folded in 100 ms batches
with delta coalescing, so streaming costs ~10 store notifications per second and re-renders
only the row that changed. User actions (`USER_MESSAGE`, `CONFIRMATION_RESPONSE`,
`RUN_CANCELLED`) are log entries too, so any conversation — live, fixture, or server replay —
renders identically from its log alone.
