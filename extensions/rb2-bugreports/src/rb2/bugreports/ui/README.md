# @ragbits/bugreports

The chat UI of the [`rb2-bugreports`](https://pypi.org/project/rb2-bugreports/) extension for Ragbits v2.
Adds the flow for reporting a problem or an idea from the chat, including the choice of which turns to share.

## Who needs this package

Install it only if you embed `ChatWidget` or `ChatPopup` from `@ragbits/chat` in your own React app.
The stock Ragbits chat loads this UI from the `rb2-bugreports` Python package, so there is nothing to
install from npm.

## Use

Install `rb2-bugreports` in the Python project that serves the agent, then add the UI to the React app:

```sh
npm install @ragbits/bugreports @ragbits/chat @ragbits/agui @ragbits/agui-react
```

Register the plugin once, before the widget mounts:

```tsx
import { ChatWidget, registerChatPlugin } from '@ragbits/chat'
import bugreports from '@ragbits/bugreports'

registerChatPlugin(bugreports)

export function SupportChat() {
    return <ChatWidget url="https://helpdesk.example.com/agui" variant="embedded" />
}
```

The components use Tailwind CSS v4 classes. Beside the setup described in the
[embedding guide](https://ragbits.dev/embed.html#extension-plugins), add this package to your stylesheet's
sources, relative to that file:

```css
@source '../node_modules/@ragbits/bugreports/dist';
```

Also exported: `ReportFlow`, for a host that opens the flow from its own controls.

## Limits

- The plugin runs only while the server enables the `bugreports` extension.
- Keep this package and `rb2-bugreports` on the same version.
- React 18 or 19 is required.

## Documentation

- [The bugreports extension](https://ragbits.dev/ext-bugreports.html)
- [Embed the chat](https://ragbits.dev/embed.html)
