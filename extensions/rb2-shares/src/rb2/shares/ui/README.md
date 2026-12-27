# @ragbits/shares

The chat UI of the [`rb2-shares`](https://pypi.org/project/rb2-shares/) extension for Ragbits v2.
Adds the Share action and dialog for a conversation's owner, and the banner a recipient sees above a shared conversation.

## Who needs this package

Install it only if you embed `ChatWidget` or `ChatPopup` from `@ragbits/chat` in your own React app.
The stock Ragbits chat loads this UI from the `rb2-shares` Python package, so there is nothing to
install from npm.

## Use

Install `rb2-shares` in the Python project that serves the agent, then add the UI to the React app:

```sh
npm install @ragbits/shares @ragbits/chat @ragbits/agui @ragbits/agui-react
```

Register the plugin once, before the widget mounts:

```tsx
import { ChatWidget, registerChatPlugin } from '@ragbits/chat'
import shares from '@ragbits/shares'

registerChatPlugin(shares)

export function SupportChat() {
    return <ChatWidget url="https://helpdesk.example.com/agui" variant="embedded" />
}
```

The components use Tailwind CSS v4 classes. Beside the setup described in the
[embedding guide](https://ragbits.dev/embed.html#extension-plugins), add this package to your stylesheet's
sources, relative to that file:

```css
@source '../node_modules/@ragbits/shares/dist';
```

Also exported: `ShareDialog`, `ShareForm`, `RecipientPicker` and `RecipientBanner`.

## Limits

- The plugin runs only while the server enables the `shares` extension.
- Keep this package and `rb2-shares` on the same version.
- React 18 or 19 is required.

## Documentation

- [The shares extension](https://ragbits.dev/ext-shares.html)
- [Embed the chat](https://ragbits.dev/embed.html)
