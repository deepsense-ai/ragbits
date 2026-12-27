# @ragbits/files

The chat UI of the [`rb2-files`](https://pypi.org/project/rb2-files/) extension for Ragbits v2.
Adds a card for each file the agent generated, with a download and page previews, and a header action listing the conversation's files.

## Who needs this package

Install it only if you embed `ChatWidget` or `ChatPopup` from `@ragbits/chat` in your own React app.
The stock Ragbits chat loads this UI from the `rb2-files` Python package, so there is nothing to
install from npm.

## Use

Install `rb2-files` in the Python project that serves the agent, then add the UI to the React app:

```sh
npm install @ragbits/files @ragbits/chat @ragbits/agui @ragbits/agui-react
```

Register the plugin once, before the widget mounts:

```tsx
import { ChatWidget, registerChatPlugin } from '@ragbits/chat'
import files from '@ragbits/files'

registerChatPlugin(files)

export function SupportChat() {
    return <ChatWidget url="https://helpdesk.example.com/agui" variant="embedded" />
}
```

The components use Tailwind CSS v4 classes. Beside the setup described in the
[embedding guide](https://ragbits.dev/embed.html#extension-plugins), add this package to your stylesheet's
sources, relative to that file:

```css
@source '../node_modules/@ragbits/files/dist';
```

Also exported: `GeneratedFileCard`, `PageImage` and `listGeneratedFiles`.

## Limits

- The plugin runs only while the server enables the `files` extension.
- Keep this package and `rb2-files` on the same version.
- React 18 or 19 is required.

## Documentation

- [The files extension](https://ragbits.dev/ext-files.html)
- [Embed the chat](https://ragbits.dev/embed.html)
