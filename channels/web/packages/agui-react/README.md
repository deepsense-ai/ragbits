# @ragbits/agui-react

React components and hooks that draw a Ragbits v2 conversation from AG-UI events: messages, tool
calls, confirmation cards, sources and the conversation list. It also carries the theme stylesheets
the Ragbits chat uses.

Use this package to build your own chat layout. If you want the complete chat with a composer, history
and sign-in, use [`@ragbits/chat`](https://www.npmjs.com/package/@ragbits/chat), which is built on it.

## Install

```sh
npm install @ragbits/agui-react @ragbits/agui
```

React 18 or 19 is a peer dependency. The components are styled with Tailwind CSS v4 classes and the
package contains no compiled utility CSS, so your app needs Tailwind and this in its stylesheet:

```css
@import 'tailwindcss';
@import '@ragbits/agui-react/theme.css';
@source '../node_modules/@ragbits/agui-react/dist';
```

The `@source` path is relative to the stylesheet. `themes/deepsense.css` and `themes/ragbits.css` add
two more themes.

## Example

```tsx
import { ChatStore } from '@ragbits/agui'
import { ConversationView, useChatState } from '@ragbits/agui-react'

const store = new ChatStore({ url: 'http://localhost:8100/agui' })

export function Chat() {
    const { conversation, phase } = useChatState(store)
    return (
        <div>
            <ConversationView items={conversation.items} phase={phase} />
            <button onClick={() => store.sendMessage('Where is my order?')}>Ask</button>
        </div>
    )
}
```

To answer confirmation cards, pass `onRespondToConfirmation`. To draw your own events, wrap the view in
`AguiProvider` with `renderers`.

## Limits

- There is no composer and no sign-in screen. Those are in `@ragbits/chat`.
- The package loads no fonts.

## Documentation

- [Embed the chat](https://ragbits.dev/embed.html): the packages, styling and custom clients
- [Themes](https://ragbits.dev/themes.html)
