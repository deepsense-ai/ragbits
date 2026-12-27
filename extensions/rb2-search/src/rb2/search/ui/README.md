# @ragbits/search

The chat UI of the [`rb2-search`](https://pypi.org/project/rb2-search/) extension for Ragbits v2.
Adds the search field at the top of the chat, the Ctrl+K or Cmd+K shortcut, and the search dialog.

## Who needs this package

Install it only if you embed `ChatWidget` or `ChatPopup` from `@ragbits/chat` in your own React app.
The stock Ragbits chat loads this UI from the `rb2-search` Python package, so there is nothing to
install from npm.

## Use

Install `rb2-search` in the Python project that serves the agent, then add the UI to the React app:

```sh
npm install @ragbits/search @ragbits/chat @ragbits/agui @ragbits/agui-react
```

Register the plugin once, before the widget mounts:

```tsx
import { ChatWidget, registerChatPlugin } from '@ragbits/chat'
import search from '@ragbits/search'

registerChatPlugin(search)

export function SupportChat() {
    return <ChatWidget url="https://helpdesk.example.com/agui" variant="embedded" />
}
```

The components use Tailwind CSS v4 classes. Beside the setup described in the
[embedding guide](https://ragbits.dev/embed.html#extension-plugins), add this package to your stylesheet's
sources, relative to that file:

```css
@source '../node_modules/@ragbits/search/dist';
```

Also exported: `SearchPalette` and `createSearch`.

## Limits

- The plugin runs only while the server enables the `search` extension.
- Keep this package and `rb2-search` on the same version.
- React 18 or 19 is required.

## Documentation

- [The search extension](https://ragbits.dev/ext-search.html)
- [Embed the chat](https://ragbits.dev/embed.html)
