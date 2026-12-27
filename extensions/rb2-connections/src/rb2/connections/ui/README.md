# @ragbits/connections

The chat UI of the [`rb2-connections`](https://pypi.org/project/rb2-connections/) extension for Ragbits v2.
Adds the Connections entry and panel, and the card a turn shows when the agent needs a service the person has not connected.

## Who needs this package

Install it only if you embed `ChatWidget` or `ChatPopup` from `@ragbits/chat` in your own React app.
The stock Ragbits chat loads this UI from the `rb2-connections` Python package, so there is nothing to
install from npm.

## Use

Install `rb2-connections` in the Python project that serves the agent, then add the UI to the React app:

```sh
npm install @ragbits/connections @ragbits/chat @ragbits/agui @ragbits/agui-react
```

Register the plugin once, before the widget mounts:

```tsx
import { ChatWidget, registerChatPlugin } from '@ragbits/chat'
import connections from '@ragbits/connections'

registerChatPlugin(connections)

export function SupportChat() {
    return <ChatWidget url="https://helpdesk.example.com/agui" variant="embedded" />
}
```

The components use Tailwind CSS v4 classes. Beside the setup described in the
[embedding guide](https://ragbits.dev/embed.html#extension-plugins), add this package to your stylesheet's
sources, relative to that file:

```css
@source '../node_modules/@ragbits/connections/dist';
```

Also exported: `ConnectionRequiredCard`. The panel itself, `ConnectionsPanel`, is in `@ragbits/agui-react`.

## Limits

- The plugin runs only while the server enables the `connections` extension.
- Nothing shows until the application declares a connection on the server.
- Keep this package and `rb2-connections` on the same version.
- React 18 or 19 is required.

## Documentation

- [The connections extension](https://ragbits.dev/ext-connections.html)
- [Embed the chat](https://ragbits.dev/embed.html)
