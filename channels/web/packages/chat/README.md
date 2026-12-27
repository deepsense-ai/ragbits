# @ragbits/chat

The Ragbits v2 chat as a React component. `ChatWidget` fills a page or a panel, and `ChatPopup` is a
button in a corner that opens the chat in a card. Both talk to a server built with the
[`rb2`](https://pypi.org/project/rb2/) Python package.

Use this package to put the chat inside your own React app. You do not need it to use the stock chat,
which Ragbits already serves.

## Install

```sh
npm install @ragbits/chat @ragbits/agui @ragbits/agui-react
```

React 18 or 19 is a peer dependency. The components are styled with Tailwind CSS v4 classes and the
packages contain no compiled utility CSS, so your app needs Tailwind and this in its stylesheet:

```css
@import 'tailwindcss';
@import '@ragbits/agui-react/theme.css';
@import '@ragbits/agui-react/themes/deepsense.css';
@source '../node_modules/@ragbits/agui-react/dist';
@source '../node_modules/@ragbits/chat/dist';
```

The `@source` paths are relative to the stylesheet.

## Example

```tsx
import { ChatPopup, ChatWidget } from '@ragbits/chat'

const AGUI_URL = 'https://helpdesk.example.com/agui'

// A panel: the widget fills the box you give it.
export function SupportPanel() {
    return (
        <aside className="h-full w-96 border-l">
            <ChatWidget url={AGUI_URL} variant="embedded" title="Helpdesk" />
        </aside>
    )
}

// A button in the corner that opens the chat in a card.
export function SupportPopup() {
    return <ChatPopup url={AGUI_URL} position="bottom-right" />
}
```

For a whole page, use `variant="full"`, which is the default.

To add the UI of an extension such as feedback or memory, install its `@ragbits/*` package and pass
its default export to `registerChatPlugin` before the widget mounts. Your own additions go in the
`plugins` prop.

## Limits

- The embedded widget and the popup have no sign-in screen. When the server answers 401 they show an
  expired session and call `onAuthError`.
- On another origin, the server must list your app in `AGUI_ALLOWED_ORIGINS`. The launcher's session
  cookie is sent only between pages of the same site.
- An embedded widget does not download extension code from the server. Register each extension's UI
  yourself.

## Documentation

- [Embed the chat](https://ragbits.dev/embed.html): every prop, styling and sign-in
- [Extend the chat UI](https://ragbits.dev/chat-plugins.html): the plugin reference
