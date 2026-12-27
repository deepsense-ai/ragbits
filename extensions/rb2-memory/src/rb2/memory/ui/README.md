# @ragbits/memory

The chat UI of the [`rb2-memory`](https://pypi.org/project/rb2-memory/) extension for Ragbits v2.
Adds the Memory entry and panel, the notice a turn shows when something was saved, and the cards that ask before saving.

## Who needs this package

Install it only if you embed `ChatWidget` or `ChatPopup` from `@ragbits/chat` in your own React app.
The stock Ragbits chat loads this UI from the `rb2-memory` Python package, so there is nothing to
install from npm.

## Use

Install `rb2-memory` in the Python project that serves the agent, then add the UI to the React app:

```sh
npm install @ragbits/memory @ragbits/chat @ragbits/agui @ragbits/agui-react
```

Register the plugin once, before the widget mounts:

```tsx
import { ChatWidget, registerChatPlugin } from '@ragbits/chat'
import memory from '@ragbits/memory'

registerChatPlugin(memory)

export function SupportChat() {
    return <ChatWidget url="https://helpdesk.example.com/agui" variant="embedded" />
}
```

The components use Tailwind CSS v4 classes. Beside the setup described in the
[embedding guide](https://ragbits.dev/embed.html#extension-plugins), add this package to your stylesheet's
sources, relative to that file:

```css
@source '../node_modules/@ragbits/memory/dist';
```

Also exported: `MemoryPanel`, `MemoryProposalCard`, `MemorySavedNotice` and `createMemoryClient`.

## Limits

- The plugin runs only while the server enables the `memory` extension.
- Nothing shows until memory has a cipher on the server.
- Keep this package and `rb2-memory` on the same version.
- React 18 or 19 is required.

## Documentation

- [The memory extension](https://ragbits.dev/ext-memory.html)
- [Embed the chat](https://ragbits.dev/embed.html)
