# @ragbits/breakdown

The chat UI of the [`rb2-breakdown`](https://pypi.org/project/rb2-breakdown/) extension for Ragbits v2.
Adds the breakdown canvas beside the chat, a card in the transcript for each turn that changed a breakdown, and a header action that reopens the canvas.

## Who needs this package

Install it only if you embed `ChatWidget` or `ChatPopup` from `@ragbits/chat` in your own React app.
The stock Ragbits chat loads this UI from the `rb2-breakdown` Python package, so there is nothing to
install from npm.

## Use

Install `rb2-breakdown` in the Python project that serves the agent, then add the UI to the React app:

```sh
npm install @ragbits/breakdown @ragbits/chat @ragbits/agui @ragbits/agui-react
```

Register the plugin once, before the widget mounts:

```tsx
import { ChatWidget, registerChatPlugin } from '@ragbits/chat'
import breakdown from '@ragbits/breakdown'
import '@ragbits/breakdown/style.css'

registerChatPlugin(breakdown)

export function SupportChat() {
    return <ChatWidget url="https://helpdesk.example.com/agui" variant="embedded" />
}
```

The components use Tailwind CSS v4 classes. Beside the setup described in the
[embedding guide](https://ragbits.dev/embed.html#extension-plugins), add this package to your stylesheet's
sources, relative to that file:

```css
@source '../node_modules/@ragbits/breakdown/dist';
```

Also exported: `BreakdownCanvas`, `BreakdownCard` and the API client, for a host that builds its own layout.

## Limits

- The plugin runs only while the server enables the `breakdown` extension.
- Nothing shows until the application configures `breakdown(...)` on the server.
- Keep this package and `rb2-breakdown` on the same version.
- React 18 or 19 is required.

## Documentation

- [The breakdown extension](https://ragbits.dev/ext-breakdown.html)
- [Embed the chat](https://ragbits.dev/embed.html)
