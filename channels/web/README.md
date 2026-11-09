# ragbits AG-UI frontend

An AG-UI-native React frontend: the UI renders protocol events directly — there is no
`ChatResponse` mapping layer. A conversation is a pure fold over an event log (see
[ADR 0003](../../docs.old/adr/0003-the-browser-is-a-pure-fold-of-the-event-log.md)).

## Layout

| Path                  | Package               | What it is                                                                 |
| --------------------- | --------------------- | -------------------------------------------------------------------------- |
| `packages/agui`       | `@ragbits/agui`       | Framework-free protocol core: event types, SSE transport, the `foldLog` reducer, the batching `ChatStore`, and recorded fixtures. |
| `packages/agui-react` | `@ragbits/agui-react` | Pure React components (timeline blocks + one card per event type), hooks, and the shared theme tokens. |
| `apps/admin` | `admin` | React operator console served by the Rust launcher at `/admin/`. |
| `packages/chat`       | `@ragbits/chat`       | The complete chat experience as an embeddable widget: `ChatWidget` (full-page or embedded variant) and `ChatPopup` (messenger-style floating launcher). |
| `apps/chat`           | `chat`                | The standalone chat app — `ChatWidget` in its full-page variant (dev server on :5173). |
| `apps/embed-demo`     | `embed-demo`          | A fake host app showcasing the embedded variants: docked sidebar panel + messenger popup (dev server on :5175). |
| `apps/event-browser`  | `event-browser`       | The protocol catalog: every event type with wire payload + rendered card, and replayable scenario logs (dev server on :5174). |

Apps import package *sources* via Vite aliases — there is no package build step before `dev`.
The extension web surfaces (`@ragbits-ext/*`, at `../../extensions/*/src/rb2/*/ui`) are members of this
workspace too, so one `npm install` links them; `ragbits-ui build` compiles their sources into the
chat app. A host *outside* this repo imports the packages and web surfaces from their library
build instead — see [Library build](#library-build).

## Run

```bash
npm install

npm run dev:chat      # chat → http://localhost:5173  (expects the AG-UI server on :8100)
npm run dev:browser   # event browser → http://localhost:5174  (fully static, no backend)
npm run dev:embed     # embedding demo → http://localhost:5175  (expects the AG-UI server on :8100)

npm test              # vitest: reducer, SSE parser, store batching, component catalog
npm run typecheck
npm run build         # production builds of the apps → apps/*/dist
npm run build:lib     # library build of every package and extension web surface → */dist
npm run smoke         # a throwaway project outside the repo imports the built output
```

## Library build

Every package and every extension web surface ships a `dist/` — ESM with source maps, a `.d.ts`
per module, and (for `@ragbits/agui-react`) the stylesheets — and its `package.json` `main`,
`types` and `exports` point there ([ADR 0099](../../docs.old/adr/0099-packages-and-web-surfaces-ship-a-library-build.md)).

```bash
npm run build:lib                         # all seven: packages first, then the web surfaces
npm run build:packages                    # @ragbits/agui, @ragbits/agui-react, @ragbits/chat
npm run build:extensions                  # @ragbits-ext/bugreports, connections, feedback, settings
npm run build -w @ragbits-ext/settings      # any one of them
```

Each package's `build` script runs `scripts/build-lib.mjs` from the package directory. The
package's `exports` field is the build spec: a `./dist/<name>.js` target is an entry compiled
from `src/<name>.ts[x]` (or `src/<name>/index.ts[x]`); any other `./dist/...` target is copied
from the same path under `src/`. To add an entry, add an export. Every bare import (`react`,
`@ragbits/*`, `dompurify`, `marked`) stays external — the consumer's bundler resolves it.

`npm run smoke` (`scripts/consumer-smoke.sh`) is the acceptance test: it `npm pack`s the chat
package, its two dependencies and the settings web surface, installs the tarballs into a
temporary project with react and TypeScript, typechecks an import of both under
`moduleResolution: bundler` and `node16`, and imports both in plain Node. Nothing from this
workspace's `node_modules` is reachable there.

### Consuming from another project

Until the packages are on a registry, add this repo as a git submodule and list the packages as
workspace members of your project — the same shape this workspace uses, and the same
`npm run build` in each:

```jsonc
// package.json of the host project
{
  "workspaces": [
    "vendor/ragbits/channels/web/packages/*",
    "vendor/ragbits/extensions/*/src/rb2/*/ui"
  ],
  "dependencies": {
    "@ragbits/chat": "*",
    "@ragbits-ext/settings": "*"
  }
}
```

```bash
npm install
npm run build -w @ragbits/agui -w @ragbits/agui-react -w @ragbits/chat -w @ragbits-ext/settings
```

```tsx
import { ChatWidget, registerChatPlugin } from '@ragbits/chat'
import settings from '@ragbits-ext/settings'
import '@ragbits/agui-react/theme.css'
import '@ragbits/agui-react/themes/deepsense.css'

registerChatPlugin(settings)
<ChatWidget url="https://agent.example.com/agui" variant="full" />
```

The components are styled with Tailwind utility classes and the packages ship no compiled
utility CSS, so a host using Tailwind v4 adds the packages to its sources:

```css
@import 'tailwindcss';
@import '@ragbits/agui-react/theme.css';
@source '../node_modules/@ragbits/agui-react/dist';
@source '../node_modules/@ragbits/chat/dist';
@source '../node_modules/@ragbits-ext/settings/dist';
```

A web surface registered this way is one the host enables unconditionally; the server's
`ui.plugins` still decides which of the *composed-in* surfaces the stock host app shows.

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
Hosts using Tailwind must add `@source` lines for the widget's sources (`packages/chat/src` and
`packages/agui-react/src` in this workspace, the packages' `dist/` from a host outside it) so the
widget's utility classes are generated — see `apps/embed-demo/src/index.css`. `apps/embed-demo` is a working demo of both embedded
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
