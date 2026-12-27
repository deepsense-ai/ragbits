# @ragbits/settings

The chat UI of the [`rb2-settings`](https://pypi.org/project/rb2-settings/) extension for Ragbits v2.
Adds the Settings entry and the form the application declared on the server.

## Who needs this package

Install it only if you embed `ChatWidget` or `ChatPopup` from `@ragbits/chat` in your own React app.
The stock Ragbits chat loads this UI from the `rb2-settings` Python package, so there is nothing to
install from npm.

## Use

Install `rb2-settings` in the Python project that serves the agent, then add the UI to the React app:

```sh
npm install @ragbits/settings @ragbits/chat @ragbits/agui @ragbits/agui-react
```

Register the plugin once, before the widget mounts:

```tsx
import { ChatWidget, registerChatPlugin } from '@ragbits/chat'
import settings from '@ragbits/settings'

registerChatPlugin(settings)

export function SupportChat() {
    return <ChatWidget url="https://helpdesk.example.com/agui" variant="embedded" />
}
```

The components use Tailwind CSS v4 classes. Beside the setup described in the
[embedding guide](https://ragbits.dev/embed.html#extension-plugins), add this package to your stylesheet's
sources, relative to that file:

```css
@source '../node_modules/@ragbits/settings/dist';
```

Also exported: `SettingsForm` and `SettingsModal`.

## Limits

- The plugin runs only while the server enables the `settings` extension.
- Nothing shows until the application declares a form.
- Keep this package and `rb2-settings` on the same version.
- React 18 or 19 is required.

## Documentation

- [The settings extension](https://ragbits.dev/ext-settings.html)
- [Embed the chat](https://ragbits.dev/embed.html)
