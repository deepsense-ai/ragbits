# @ragbits/permissions

The chat UI of the [`rb2-permissions`](https://pypi.org/project/rb2-permissions/) extension for Ragbits v2.
Adds an Admin console link to the workspace menu for people who hold the `permissions:admin` scope. Scopes and roles are edited in the launcher console, not in the chat.

## Who needs this package

Install it only if you embed `ChatWidget` or `ChatPopup` from `@ragbits/chat` in your own React app.
The stock Ragbits chat loads this UI from the `rb2-permissions` Python package, so there is nothing to
install from npm.

## Use

Install `rb2-permissions` in the Python project that serves the agent, then add the UI to the React app:

```sh
npm install @ragbits/permissions @ragbits/chat @ragbits/agui @ragbits/agui-react
```

Register the plugin once, before the widget mounts:

```tsx
import { ChatWidget, registerChatPlugin } from '@ragbits/chat'
import permissions from '@ragbits/permissions'

registerChatPlugin(permissions)

export function SupportChat() {
    return <ChatWidget url="https://helpdesk.example.com/agui" variant="embedded" />
}
```

The components use Tailwind CSS v4 classes. Beside the setup described in the
[embedding guide](https://ragbits.dev/embed.html#extension-plugins), add this package to your stylesheet's
sources, relative to that file:

```css
@source '../node_modules/@ragbits/permissions/dist';
```

Also exported: `PermissionsClient`. Its `me()` method returns the scopes the signed-in person holds, which another plugin can check before it shows a control.

## Limits

- The plugin runs only while the server enables the `permissions` extension.
- Keep this package and `rb2-permissions` on the same version.
- React 18 or 19 is required.

## Documentation

- [The permissions extension](https://ragbits.dev/ext-permissions.html)
- [Embed the chat](https://ragbits.dev/embed.html)
