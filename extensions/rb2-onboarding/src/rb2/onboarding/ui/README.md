# @ragbits/onboarding

The chat UI of the [`rb2-onboarding`](https://pypi.org/project/rb2-onboarding/) extension for Ragbits v2.
Adds a guided tour of the chat and a What's new panel with the application's release notes.

## Who needs this package

Install it only if you embed `ChatWidget` or `ChatPopup` from `@ragbits/chat` in your own React app.
The stock Ragbits chat loads this UI from the `rb2-onboarding` Python package, so there is nothing to
install from npm.

## Use

Install `rb2-onboarding` in the Python project that serves the agent, then add the UI to the React app:

```sh
npm install @ragbits/onboarding @ragbits/chat @ragbits/agui @ragbits/agui-react
```

Register the plugin once, before the widget mounts:

```tsx
import { ChatWidget, registerChatPlugin } from '@ragbits/chat'
import onboarding from '@ragbits/onboarding'

registerChatPlugin(onboarding)

export function SupportChat() {
    return <ChatWidget url="https://helpdesk.example.com/agui" variant="embedded" />
}
```

The components use Tailwind CSS v4 classes. Beside the setup described in the
[embedding guide](https://ragbits.dev/embed.html#extension-plugins), add this package to your stylesheet's
sources, relative to that file:

```css
@source '../node_modules/@ragbits/onboarding/dist';
```

## Limits

- The plugin runs only while the server enables the `onboarding` extension.
- Nothing shows until the application turns on the tour or supplies release notes.
- Keep this package and `rb2-onboarding` on the same version.
- React 18 or 19 is required.

## Documentation

- [The onboarding extension](https://ragbits.dev/ext-onboarding.html)
- [Embed the chat](https://ragbits.dev/embed.html)
