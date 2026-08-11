# The chat popup

`ChatPopup` (`@ragbits/chat`) is the messenger-style variant: a floating launcher button pinned
to a viewport corner that opens the embedded [`ChatWidget`](chat-widget.md) in a card above it.
It is a thin shell — every widget prop except `variant`, `onClose`, and `className` passes
straight through, so auth (`token`), plugins, and theming work exactly as they do on the widget.

```tsx
<ChatPopup url={AGUI_URL} token={EMBED_TOKEN} position="bottom-right" />
```

## Props

| Prop | Meaning |
| --- | --- |
| `position` | `bottom-right` (default) or `bottom-left`. |
| `defaultOpen` | Open on mount instead of waiting for a click. |
| `label` | Accessible label for the launcher button (default "Chat with the agent"). |
| …everything else | Forwarded to `ChatWidget` (`variant` is pinned to `embedded`; the widget's ✕ closes the popup). |

## Behavior worth knowing

- **The panel stays mounted while closed** — just hidden. A conversation, including a stream in
  flight, survives closing and reopening the popup.
- The card sizes itself to `min(37.5rem, viewport − launcher)` tall and
  `min(24rem, viewport − margin)` wide, so it degrades sensibly on small screens.
- **`shareToken` needs `defaultOpen`.** A closed popup still loads the shared conversation, so a
  host that routes a share link into the popup should also open it — otherwise the share lands
  behind the launcher.
