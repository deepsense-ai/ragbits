---
title: Embed the chat
eyebrow: Guide
lede: Host the chat inside your own React product: as a whole page, as a panel sized by your layout, or as a launcher button in a corner. This page covers installing the packages, every prop, sign-in across origins and what a client of your own reads from the server.
---

## The packages

The web chat is three packages in [`channels/web/packages`](https://github.com/deepsense-ai/ragbits/tree/main/channels/web/packages). The chat app the web channel serves is `ChatWidget` from `@ragbits/chat` in its full-page variant, so what you embed is the same component.

| Package | What it is |
| --- | --- |
| `@ragbits/chat` | `ChatWidget`, `ChatPopup`, the plugin types and the extension UI shell. The one you import. |
| `@ragbits/agui-react` | The React components that render a conversation, and the stylesheets. |
| `@ragbits/agui` | The protocol core with no framework in it: event types, the streaming transport, the conversation store. |

For a custom client, call `runAgent` from `@ragbits/agui` with a `RunAgentInput`. The server describes this JSON body under `POST /agui` in OpenAPI. Use `RunInputMessage[]` for outgoing messages and keep `AguiMessage` for replay. Every outgoing message needs an `id` and a `role`. An inline attachment needs `mimeType` on its `data` source. A `url` source may omit it.

The read routes a client calls besides it are described there too: the conversation list, replay, activity and usage, `GET /api/config`, `GET /health` and `GET /blobs/{blob_id}`. Each names its response schema and the refusals to expect, such as `401` before sign-in and `404` for a conversation or blob the caller may not read. Extensions add keys to these payloads, so the schemas allow extra properties: ignore the keys you do not know. A blob downloads as binary in the media type it was stored with, always as an attachment.

```ts
import { newId, type RunAgentInput } from '@ragbits/agui'

const input: RunAgentInput = {
    threadId: newId(),
    runId: newId(),
    messages: [{ id: newId(), role: 'user', content: 'Where is my order?' }],
    tools: [],
    context: [],
    state: {},
    forwardedProps: {},
}
```

Reuse the thread ID across turns and generate a fresh run ID for each request. To have Ragbits allocate a thread, send an empty `threadId` and keep the ID returned by `RUN_STARTED`. When lifecycle events include IDs, they must match the requested run and the chosen thread. The client also accepts older streams that omit the IDs.

The response uses `text/event-stream`. Both `RUN_FINISHED` and `RUN_ERROR` reach `onEvent`. Keep listening after the reply finishes to receive follow-up suggestions or a late save failure. A mismatched ID, malformed event or stream ending without a terminal event calls `onError`, followed by `onClose`. Calling the returned cancel function stops delivery immediately, including buffered events, and calls `onClose` without `onError`.

### One client for every route

`createClient` from `@ragbits/agui` sets up the base URL, headers, `fetch` and sign-in handling once. History, connections, configuration and runs then share that setup. Creating the client sends no request.

```ts
import { createClient } from '@ragbits/agui'

const ragbits = createClient({
    baseUrl: 'https://example.com/assistant', // origin plus any proxy prefix, no /api or /agui
    headers: { Authorization: `Bearer ${token}` },
    onAuthError: () => showSignIn(),          // after any 401, before the call fails
    // fetchFn: customFetch,                  // optional, defaults to the global fetch
})

const config = await ragbits.configuration()           // GET /api/config, normalized
const conversations = await ragbits.history.list()     // a HistoryClient
const connections = await ragbits.connections.list()   // a ConnectionsClient
const cancel = ragbits.run(input, { onEvent, onError, onClose })  // POST /agui, as runAgent
const response = await ragbits.request('/api/memory')  // any other route beneath the base
```

Every request stays under `baseUrl`, including its proxy prefix. A route that would leave it is refused before any credentials are sent. Requests include cookies. Headers you pass to `run` override the client's headers of the same name. `request` returns the raw response, including errors. Pass it to `requireApiSuccess` for the standard error handling. `HistoryClient`, `ConnectionsClient`, `fetchUiConfig` and `runAgent` remain available on their own and now also accept `fetchFn` and `onAuthError`.

For async iteration, use `ragbits.stream('Hello')` on the configured client or call `streamAgent(url, inputOrText, options)`. Text becomes one user message. Omitted fields get a fresh thread ID, a fresh run ID and empty lists and maps. `agentRequest` builds the same `RunAgentInput` without sending it, and `userMessage` builds a single message with a fresh ID.

```ts
import { streamAgent } from '@ragbits/agui'

let reply = ''
const run = streamAgent('/agui', 'Where is my order?')
for await (const event of run) {
    if (event.type === 'TEXT_MESSAGE_CONTENT') reply += event.delta
}

const next = streamAgent('/agui', 'And the invoice?', { threadId: run.threadId })
```

The options combine request fields (`threadId`, `runId`, `messages`, `tools`, `context`, `state`, `forwardedProps`, `resume`, `parentRunId`) with the `runAgent` options (`headers`, `signal`, `fetchFn`). Pass `threadId: ''` to have Ragbits allocate the thread. `run.threadId` then reports the ID from `RUN_STARTED`. The request starts when iteration begins, and a stream can be iterated once. It uses `runAgent`, so the same validation applies. The loop yields `RUN_FINISHED`, `RUN_ERROR` and the events after the reply until the server closes the stream. `run.finished`, `run.runError` and `run.interrupts` keep the terminal event. Answer interrupts with `resume` on the next request. A transport or protocol failure is thrown after the events that arrived before it, usually as `RunAgentError`. Calling `run.cancel()`, aborting `signal` or leaving the loop early ends iteration without an error and discards buffered events.

Catch `ApiError` to inspect an HTTP failure across clients. Its `status`, `response`, `detail` and `retryAfterSeconds` fields let you handle refusals and throttling without parsing the message. A network failure can occur before any response arrives.

A `ChatStore` client answers a confirmation card with `store.respondToConfirmation(id, response)`. The response is an `InterruptResponse`, chosen by `kind`:

| `kind` | Answer | Resume payload |
| --- | --- | --- |
| `'approve'` | Run the tool call as proposed. | `{ approved: true }` |
| `'reject'` | Decline the tool call. | `{ approved: false }` |
| `'approveEdited'` | Run it with `editedArgs` instead. The server decides whether to accept them. | `{ approved: true, editedArgs }` |
| `'answer'` | Answer a questionnaire card with `answer`. The card shows as answered. | `answer`, unchanged |

```ts
store.respondToConfirmation(card.confirmationId, { kind: 'approveEdited', editedArgs: { amount: 50 } })
```

When a run raises several cards, the store holds the answers until none is pending and sends them in one resume. A response without a known `kind`, or without its `editedArgs` or `answer` object, throws `TypeError` and changes nothing. The older positional form `respondToConfirmation(id, confirmed, editedArgs?, answer?)` still works and sends the same payloads. `interruptResponseOf(confirmed, editedArgs, answer)` converts its arguments, for example inside a renderer's `onRespondToConfirmation` callback, which keeps its positional signature.

To see every AG-UI event type as it travels and as these components draw it, run [`examples/agui-components`](https://github.com/deepsense-ai/ragbits/tree/main/examples/agui-components): a mock server with no SDK behind it, driving an event browser.

<div class="note warn"><span class="glyph">!</span><p>The packages are not on the npm registry. Until they are, a host takes them from a checkout of the repository, as npm workspace members, and builds them itself.</p></div>

Add the repository to your project, as a git submodule or a clone under `vendor/ragbits`, and list the packages as workspaces:

```json title="package.json"
{
  "workspaces": ["vendor/ragbits/channels/web/packages/*"],
  "dependencies": { "@ragbits/chat": "^2.0.0-rc.2", "@ragbits/agui": "^2.0.0-rc.2", "@ragbits/agui-react": "^2.0.0-rc.2" }
}
```

```bash
npm install
npm run build -w @ragbits/agui -w @ragbits/agui-react -w @ragbits/chat
```

Each build writes a `dist/` of ES modules, type declarations and, for `@ragbits/agui-react`, the stylesheets. React 18 or 19 is a peer dependency. Nothing else is bundled in: your bundler resolves the rest.

## Add an extension to an embedded widget {#extension-plugins}

The stock chat loads [same-origin wheel modules](chat-plugins.html#runtime). An embedded `ChatWidget` or `ChatPopup` does not download executable code from its API by default. Keep the server wheel and the UI package on compatible versions.

For example, install `rb2-feedback` in the Python project. In the React host, add `vendor/ragbits/extensions/rb2-feedback/src/rb2/feedback/ui` to the workspace list above and `"@ragbits/feedback": "^2.0.0-rc.2"` to its dependencies. Run `npm install` and build the libraries in order.

```bash
npm run build -w @ragbits/agui -w @ragbits/agui-react -w @ragbits/chat -w @ragbits/feedback
```

Register the local implementation once, before mounting the widget. The server activates it when `ui.plugins` includes `feedback`.

```tsx
import { ChatWidget, registerChatPlugin } from "@ragbits/chat";
import feedback from "@ragbits/feedback";

registerChatPlugin(feedback);

export function SupportChat() {
  return <ChatWidget url="/agui" variant="embedded" />;
}
```

Add `@source '../node_modules/@ragbits/feedback/dist';` to the stylesheet below. Include any CSS exported by a plugin you use, such as `@ragbits/pets/style.css`. Rebuild your React product when its local plugin code changes. For controls that belong to your product, pass the [`plugins` prop](chat-plugins.html) instead.

## Styling

The components are styled with Tailwind utility classes and the packages ship no compiled utility CSS. Your app needs Tailwind v4, the two `dist` directories among its sources, and the theme stylesheets:

```text title="src/index.css"
@import 'tailwindcss';
@import '@ragbits/agui-react/theme.css';
@import '@ragbits/agui-react/themes/deepsense.css';
@source '../node_modules/@ragbits/agui-react/dist';
@source '../node_modules/@ragbits/chat/dist';
```

- `theme.css` carries the component styles, the base palette (the theme named `default`) and the colour tokens as Tailwind theme variables.
- `themes/deepsense.css` adds the `deepsense` theme and its dark variant. Import `themes/ragbits.css` if you also offer the `ragbits` theme.
- The `@source` paths are relative to the stylesheet.
- The library loads no fonts. The `deepsense` theme asks for Outfit and falls back to the system sans, so load the font in your page if you want it.

To change colours, corners and fonts, see [Themes](themes.html).

## Three shapes

```tsx title="App.tsx"
import { ChatPopup, ChatWidget } from "@ragbits/chat";

const AGUI_URL = "https://helpdesk.acme.dev/agui";

// The whole page.
<ChatWidget url={AGUI_URL} variant="full" />

// A panel: the widget fills the box you give it.
<aside className="h-full w-96 border-l">
  <ChatWidget url={AGUI_URL} variant="embedded" title="Acme Helpdesk" />
</aside>

// A launcher button in a corner that opens the embedded widget in a card.
<ChatPopup url={AGUI_URL} position="bottom-right" />
```

<div class="table"><table>
<thead><tr><th></th><th><code>variant="full"</code></th><th><code>variant="embedded"</code></th><th><code>ChatPopup</code></th></tr></thead>
<tbody>
<tr><td>Size</td><td>Fills the viewport.</td><td>Fills its container. Give the container a height.</td><td>A fixed card above the button: at most 24rem wide and 37.5rem tall, smaller on a small screen.</td></tr>
<tr><td>Conversation list</td><td>A sidebar rail from 1024px wide, collapsible to an icon strip. Narrower, a panel that takes the conversation's place.</td><td colspan="2">A panel that takes the conversation's place.</td></tr>
<tr><td>Sign-in screen</td><td>Shown when the server reports sign-in on.</td><td colspan="2">Never. See <a href="#authentication">Authentication</a>.</td></tr>
<tr><td>Theme switcher</td><td>On by default.</td><td colspan="2">Off by default.</td></tr>
<tr><td>Remembered in the browser</td><td>The reader's theme and whether the sidebar is open.</td><td colspan="2">Nothing.</td></tr>
<tr><td>Share links</td><td>Reads <code>?share=</code> from its own address.</td><td colspan="2">Never reads the page address. The host passes <code>shareToken</code>.</td></tr>
<tr><td>Endpoint line in the footer</td><td>Shown unless <code>showProtocol={false}</code>.</td><td colspan="2">Never.</td></tr>
</tbody></table></div>

The popup keeps its widget mounted while closed, so a conversation survives closing and reopening it, including a reply that is still streaming.

## ChatWidget props

Only `url` is required.

| Prop | Type | Meaning |
| --- | --- | --- |
| `url` | `string` | The AG-UI run endpoint, the address the widget posts each turn to and streams the reply from. |
| `apiUrl` | `string` | Root of the history and config API. Default: `url` without its trailing `/agui`. |
| `variant` | <code>"full" &#124; "embedded"</code> | Default `"full"`. |
| `title`, `subtitle` | `string` | The header's name and second line. Unset, the title the server publishes. |
| `showHeader` | `boolean` | Default `true`. `false` removes the header, and with it the header's buttons and menu. |
| `logoUrl` | `string` | A square image for the sidebar rail's brand block. Unset, the server's logo (`WebChannel.set_logo`). |
| `theme` | `string` | Force a theme, such as `deepsense-dark`. Unset, the server's default, or in the full variant the theme the reader picked last. |
| `themeSwitcher` | `boolean` | Offer the theme button. Default: only in the full variant. It appears only when more than one theme is offered. |
| `className` | `string` | Extra classes on the widget's root element. |
| `onClose` | `() => void` | Puts a close button in the header and calls this when it is pressed. |
| `conversationId` | <code>string &#124; null</code> | Your router's request. An id opens that conversation from history; `null` starts a new one. Each change navigates once. Omit it to leave navigation to the widget. |
| `onConversationChange` | <code>(id: string &#124; null) =&gt; void</code> | Called when a conversation is opened, a new one is started, or the server assigns the first id. A conversation that fails to load does not call it. |
| `conversationHref` | `(id: string) => string` | Your product's address for a conversation, handed to plugins such as the share dialog. Omit it where conversations have no address. |
| `shareToken` | `string` | A share token to open. Embedded variant only. See [below](#open-a-shared-conversation). |
| `onAuthError` | `() => void` | Called once when the server answers 401. |
| `plugins` | `ChatPlugin[]` | Your own plugins. Pass a stable array, a module constant or a memo, never an inline literal. See [Extend the chat UI](chat-plugins.html). |
| `preparePlugins` | `(config: UiConfig, baseUrl: string) => Promise<void>` | Optional host callback. The widget awaits it after reading configuration and before resolving plugins and replaying events. A rejected promise stops startup and shows **Reload**. The stock app supplies its own loader. |
| `getForwardedProps` | `(run: { resume: boolean }) => Record<string, unknown>` | Client metadata sent as `forwardedProps` with each send and resume. |
| `uploadLimits` | <code>UploadLimits &#124; null</code> | Replaces the attachment limits the server publishes: `{ maxSizeBytes, maxAttachments, maxTotalBytes?, allowedMimeTypes }`. `null` offers no uploads. The server must still accept uploads (`app.set_uploads`). |
| `showProtocol` | `boolean` | Default `true`. Shows the run endpoint in the full variant's footer. |
| `localTranscripts` | `boolean` | Default `false`. See the note below. |
| `renderDocumentSource` | `DocumentSourceRenderer` | Loads and displays a cited document. See [Document sources](#document-sources-under-an-answer). |

Changing `url`, `apiUrl` or `variant` on a mounted widget starts a fresh session with an empty conversation. There is no `readOnly` prop: whether a conversation can be continued is the server's answer when it is opened.

<div class="note"><span class="pet" data-pet="head"></span><p><code>localTranscripts</code> is for an app whose server rewrites what it stores, by redaction for example. The widget keeps the turns this browser streamed, as they streamed, in the browser's IndexedDB and shows them in place of the stored copy when the conversation is opened here again. Nothing kept is sent to the server. Copies are kept per user and per server, dropped after 30 days, beyond the 200 most recent conversations or about 50 MB, and deleted on sign-out. An embedded widget on a server with sign-in on keeps nothing, because it has no sign-in screen to tell it who the user is.</p></div>

## ChatPopup props

`ChatPopup` takes every `ChatWidget` prop except `variant`, `onClose` and `className`, and adds three:

| Prop | Type | Meaning |
| --- | --- | --- |
| `position` | <code>"bottom-right" &#124; "bottom-left"</code> | The viewport corner. Default `"bottom-right"`. |
| `defaultOpen` | `boolean` | Open on mount. Default `false`. |
| `label` | `string` | The button's accessible label. Default `"Chat with the agent"`. |

## Open a shared conversation {#open-a-shared-conversation}

With the [shares](ext-shares.html) extension on, a share link is the current page's address plus `?share=<token>`. A link copied from an embedded widget therefore points at your page, and your page decides which widget gets it. Read the parameter, strip it from the address, and pass it down:

```tsx title="App.tsx"
function takeShareToken(): string | undefined {
  const params = new URLSearchParams(window.location.search);
  const token = params.get("share");
  if (!token) return undefined;
  params.delete("share");
  const query = params.toString();
  window.history.replaceState({}, "", `${window.location.pathname}${query ? `?${query}` : ""}`);
  return token;
}

const SHARE_TOKEN = takeShareToken();   // once, at module scope: the read strips the parameter

<ChatWidget url={AGUI_URL} variant="embedded" shareToken={SHARE_TOKEN} />
```

- The widget opens a token once per distinct value. A re-render with the same token does nothing; a new token opens the new conversation.
- The full variant ignores `shareToken` and reads `?share=` from its own address.
- A link that is revoked, unknown or from another organisation shows the server's reason in a notice at the top of the widget.
- A closed popup still loads the conversation. Pass `defaultOpen` with `shareToken`, or the shared conversation sits behind the button.

## Authentication {#authentication}

Browser sign-in belongs to the launcher, the process that serves your project and signs people in. The launcher serves the project at the root of its address, so `url` is that address plus `/agui`, for example `https://helpdesk.acme.dev/agui`. Never point the widget at an application instance behind it. Every request the widget makes carries the browser's cookies for that address, so the launcher's session is what identifies the user. [Sign-in providers](sign-in.html) covers how people get that session.

- **Full variant.** When the server reports sign-in on, the widget shows a sign-in screen with the providers the server lists, and the chat after it.
- **Embedded variant and popup.** There is no sign-in screen. If the server answers 401, the widget shows *Your session has expired. Refresh the page to continue.* and calls `onAuthError` once. It cannot recover by itself: send the person through sign-in, then mount the widget again.

### Across origins

A widget on `app.acme.dev` talking to `helpdesk.acme.dev` is a cross-origin caller. Two things have to hold:

1. **The server must allow your origin.** `AGUI_ALLOWED_ORIGINS` in the project's environment is the comma-separated list of origins allowed to call it with credentials. Add your product's origin to it.
2. **The browser must send the session cookie.** The launcher's session cookie is `SameSite=Lax`, so the browser attaches it only when your page and the launcher are on the same site, such as two subdomains of one domain.

| `AGUI_ALLOWED_ORIGINS` | Result |
| --- | --- |
| Unset, on a local address | `http://localhost:5173,http://localhost:5175`, the repository's own development servers. |
| Unset, with a `BASE_URL` that is not local | The server refuses to boot. Under the launcher this does not happen: it sets the variable to its own origin. A value in the project's `.env` or `[project] env` replaces that, so list both origins there. |
| Empty string | Same-origin only. |
| Contains `*` | The server refuses to boot. Browsers reject a wildcard together with credentials. |

[Configure a deployment](operate-configure.html) covers where a project's environment is set.

## When the server is unreachable

On mount the widget fetches `GET /api/config` from `apiUrl`. What happens next depends on the answer:

| Answer | The widget |
| --- | --- |
| 200 | Applies the title, welcome text, starters, themes and plugins, and in the full variant decides whether to show the sign-in screen. |
| 404 or 410 | Boots with an empty configuration. There are no server-selected plugins or starters, and sign-in is off. Unconditional host plugins still apply. |
| Anything else: no connection, a rejected cross-origin request, a 5xx | Retries every 3 seconds and logs a warning to the browser console on each attempt. |

While waiting for configuration, the full variant without an explicit token shows a loading dot until it knows whether to ask for sign-in. The embedded variant renders immediately and applies the configuration when it arrives. If `preparePlugins` fails, both variants show a reload prompt. Fix the module error before reloading.

<div class="note warn"><span class="glyph">!</span><p>A cross-origin request the server does not allow looks, from the page, exactly like a server that is down, and the server still logs a 200. If the widget retries forever against a healthy server, check <code>AGUI_ALLOWED_ORIGINS</code> first.</p></div>

## Several widgets on one page

Each mounted widget owns its conversation, its store, its theme and its scroll position. Any number can share a page.

- A widget scrolls its own container, never the window.
- A widget themes its own root element, never the document. Panels, drawers and dialogs open inside that root and cover the widget, not your page.
- Only the full variant writes preferences to browser storage, so an embedded widget never changes how the full-page app opens next time.
- Widgets pointed at different servers keep separate local transcripts.

## Document sources under an answer {#document-sources-under-an-answer}

An agent can name the documents an answer drew on. Each appears as a label directly under that answer, live and when the conversation is opened again.

On the server, emit one event per document with `rb2.document_source_event(document_id, message_id, title, metadata=None)`. `message_id` is the id of the assistant message the document belongs to. The agent function below yields ready-made AG-UI events, which the Pydantic AI adapter forwards as they are:

```python title="server.py"
from rb2 import document_source_event, text_message


@app.agent(name="helpdesk")
async def helpdesk():
    for event in text_message("Refunds are paid within fourteen days.", message_id="answer-1"):
        yield event
    yield document_source_event("refund-policy", "answer-1", "Refund policy", metadata={"page": 3})
```

- Use a different message id for each answer in a conversation.
- Emitting the same document id for the same message again replaces its label.
- `metadata` is stored in the conversation. Keep it to locators such as a page or a revision; never put credentials or the document's content in it.

In the widget, pass `renderDocumentSource` to make the labels open the document in a panel on the right:

```tsx title="App.tsx"
import { ChatWidget, type DocumentSourceRenderer } from "@ragbits/chat";

const renderDocumentSource: DocumentSourceRenderer = async (source, context) => {
  const response = await fetch(`${context.apiUrl}/api/documents/${encodeURIComponent(source.id)}`, {
    signal: context.signal,
    headers: context.authHeaders,
    credentials: "include",
  });
  if (!response.ok) throw new Error("Document unavailable");
  const body = await response.json();
  return <article style={{ whiteSpace: "pre-wrap" }}>{body.text}</article>;
};

<ChatWidget url={AGUI_URL} renderDocumentSource={renderDocumentSource} />
```

- `source` has `id`, `messageId`, `title` and `metadata`. `context` has `signal`, `apiUrl` and `authHeaders`.
- Return any React content, or a promise of it. The panel shows a loading state, and on a thrown error a message with *Retry*.
- `context.signal` aborts when the panel closes or the conversation changes. Pass it to your fetches.
- `/api/documents/…` is an endpoint of your own in this example. The widget has no document store.
- Without the prop, sources are plain labels.

If you render the transcript yourself with `ConversationView` from `@ragbits/agui-react`, handle the click with `<AguiProvider onOpenDocumentSource={...}>` and show the document in your own viewer.

## Writing your own client

A client that is not the widget talks to the same server. It posts turns to `/agui` and learns how to present itself from one public, unauthenticated endpoint. That is also how one built chat serves every project: the server, not the build, decides the title, the themes and which features exist.

```json title="GET /api/config"
{
  "authentication": { "enabled": true, "authority": "launcher", "providers": [] },
  "features": { "feedback": {} },
  "connections": { "available": [] },
  "supports_upload": false,
  "ui": {
    "title": null,
    "logo_url": null,
    "welcome": { "title": null, "message": null },
    "conversation_starters": [],
    "themes": { "available": [], "default": "deepsense", "custom": {} },
    "supports_upload": false,
    "console_url": "/admin/",
    "plugins": ["feedback"],
    "modules": {
      "feedback": {
        "apiVersion": 1,
        "digest": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
        "css": true
      }
    }
  }
}
```

This example shows an enabled feedback module with a sample digest. Use the digest from the server when constructing [module URLs](chat-plugins.html#runtime).

| Key | Meaning |
| --- | --- |
| `authentication` | Whether anything can sign a person in, and how. Each entry of `providers` has `name`, `display_name` and `kind` (`redirect` or `credentials`). The extension that owns identity may add keys. |
| `features` | The extensions’ public settings, keyed by ID. A missing key means the extension is not there. `{"enabled": false}` means it is installed but not configured, or switched off. |
| `connections.available` | The catalogue of declared connections. Per-user status is not here. |
| `ui.title` … `ui.themes` | What the [web channel's setters](channels.html) configured. `themes.custom` lists added themes by id, each with `label`, `extends`, `dark` and `stylesheet`. |
| `ui.supports_upload`, `ui.upload_limits` | The app's upload policy. `upload_limits` is present only when uploads are on. The top-level `supports_upload` mirrors the one under `ui`. |
| `ui.console_url` | Where the admin console lives. Present only when the app names one. |
| `ui.plugins` | The IDs of active web surfaces. The server derives this list. |
| `ui.modules` | Optional map keyed by extension ID. Each entry describes a wheel module with `apiVersion`, `digest` and `css`. A statically registered plugin needs no entry. |

The response also carries five constant keys the widget does not read: `customization`, `user_settings`, `debug_mode`, `conversation_history` and `show_usage`.

`/api/config` exists only when the app adds the web channel. Every server also answers `GET /api/client-config` with the two keys that do not depend on a channel:

```json title="GET /api/client-config"
{
  "authentication": { "enabled": true, "authority": "launcher", "providers": [] },
  "features": { "<extension id>": {} }
}
```

Both endpoints carry public settings only. Anything about one user, such as which connections they have linked, comes from an authenticated route.

<div class="next">
  <a href="channel-desktop.html"><small>Previous</small>Desktop app</a>
  <a class="fwd" href="extensions.html"><small>Next</small>Extensions →</a>
</div>
