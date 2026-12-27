# @ragbits/feedback

The chat UI of the [`rb2-feedback`](https://pypi.org/project/rb2-feedback/) extension for Ragbits v2.
Adds thumbs up and down under each answer, with an optional reason and note. When the application turns it on, the owner can also rate the whole conversation from 0 to 5.

## Who needs this package

Install it only if you embed `ChatWidget` or `ChatPopup` from `@ragbits/chat` in your own React app.
The stock Ragbits chat loads this UI from the `rb2-feedback` Python package, so there is nothing to
install from npm.

## Use

Install `rb2-feedback` in the Python project that serves the agent, then add the UI to the React app:

```sh
npm install @ragbits/feedback @ragbits/chat @ragbits/agui @ragbits/agui-react
```

Register the plugin once, before the widget mounts:

```tsx
import { ChatWidget, registerChatPlugin } from '@ragbits/chat'
import feedback from '@ragbits/feedback'

registerChatPlugin(feedback)

export function SupportChat() {
    return <ChatWidget url="https://helpdesk.example.com/agui" variant="embedded" />
}
```

The components use Tailwind CSS v4 classes. Beside the setup described in the
[embedding guide](https://ragbits.dev/embed.html#extension-plugins), add this package to your stylesheet's
sources, relative to that file:

```css
@source '../node_modules/@ragbits/feedback/dist';
```

## Limits

- The plugin runs only while the server enables the `feedback` extension.
- Keep this package and `rb2-feedback` on the same version.
- React 18 or 19 is required.

## Documentation

- [The feedback extension](https://ragbits.dev/ext-feedback.html)
- [Embed the chat](https://ragbits.dev/embed.html)
