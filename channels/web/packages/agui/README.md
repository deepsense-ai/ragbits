# @ragbits/agui

A TypeScript client for a Ragbits v2 server, with no UI framework. It has the AG-UI event types, the
streaming transport, clients for the history and connections routes, and `ChatStore`, which turns an
event stream into conversation state.

Use this package to write your own client. If you want the ready-made React chat, use
[`@ragbits/chat`](https://www.npmjs.com/package/@ragbits/chat).

## Install

```sh
npm install @ragbits/agui
```

## Example

```ts
import { createClient } from '@ragbits/agui'

// The server's origin plus any proxy prefix, without /api or /agui.
const ragbits = createClient({ baseUrl: 'http://localhost:8100' })

let reply = ''
const run = ragbits.stream('Where is my order?')
for await (const event of run) {
    if (event.type === 'TEXT_MESSAGE_CONTENT') reply += event.delta
}
console.log(reply)

// Continue the same conversation.
const next = ragbits.stream('And the invoice?', { threadId: run.threadId })
for await (const event of next) console.log(event.type)

const conversations = await ragbits.history.list()
```

Pass `headers` for authentication and `onAuthError` to react to a 401.

## Limits

- A stream starts when you iterate it, and can be iterated once.
- A failed run arrives as a `RUN_ERROR` event. Transport and protocol failures are thrown.
- It covers the server's core routes. Call an extension's routes with `ragbits.request('/api/...')`.
- `@ragbits/agui/fixtures` contains recorded sample events for tests and demos.

## Documentation

- [Write your own client](https://ragbits.dev/embed.html)
- [Turns, failures and error codes](https://ragbits.dev/conversation-record.html)
