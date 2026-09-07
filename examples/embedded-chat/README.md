# Embedded chat

The ragbits chat rendered inside a *host* application instead of as a standalone page. A fake
"acmedocs" app (`channels/web/apps/embed-demo`) mounts `@ragbits/chat` the three ways a host can:

1. **Full standalone app** — `<ChatWidget variant="full" />`; what `channels/web/apps/chat` ships.
2. **Docked sidebar panel** — `<ChatWidget variant="embedded" />` inside a host-sized column,
   shown/hidden by host chrome.
3. **Messenger-style popup** — `<ChatPopup />`, a floating launcher pinned to a viewport corner;
   the conversation survives closing and reopening.

Each instance owns its own store, conversation, theme, and scroll container — the widget never
touches `window` scrolling or `document.documentElement`, so any number of instances coexist on
one page.

## Run it

```bash
mise r examples:embedded-chat
```

Starts the AG-UI mock server (`../agui-components/server`, no API key needed) and the demo
frontend, then open http://localhost:5175. Ask the sidebar and the popup something at once
(try "make a plan" or "think") and watch them stream independently.

To drive it with a real agent instead of the mock, start a travel server
(`uv run examples/pydantic_travel/server.py`, see [`pydantic_travel/`](../pydantic_travel/README.md))
and run `cd channels/web && npm run dev:embed` — both serve AG-UI on :8100.

## Embedding in your own app

```tsx
import { ChatPopup, ChatWidget } from '@ragbits/chat'

// Fill any box the host provides — a sidebar, a drawer, a dashboard card:
<aside className="w-96">
    <ChatWidget url="http://localhost:8100/agui" variant="embedded" title="assistant" />
</aside>

// Or the corner launcher:
<ChatPopup url="http://localhost:8100/agui" position="bottom-right" />
```

Hosts using Tailwind must `@source` the widget package so its utility classes are generated —
see `channels/web/apps/embed-demo/src/index.css` and the [web channel README](../../channels/web/README.md).
