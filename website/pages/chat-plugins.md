---
title: Extend the chat UI
eyebrow: Reference
lede: A chat plugin adds to the web chat: a card for one of your events, a button in the header, a panel over the conversation. This page is the reference for the plugin type, the places a plugin can render, the helpers it builds on, and how the chat loads an extension’s UI.
---

## Two ways in

A plugin is one object of type `ChatPlugin`, exported by `@ragbits/chat`. The same object reaches the chat by one of two routes.

| Route | Who writes it | When it is active |
| --- | --- | --- |
| Host plugin: `<ChatWidget plugins={...}>` | The app that [embeds the chat](embed.html). | Always. With `feature` set, only while the server enables that extension. |
| Web surface: a `ui/` package inside an extension's Python package | The extension's author. | While the server enables the extension. The server lists it in `ui.plugins` in `GET /api/config`. The stock app registers wheel modules before replaying events. |

```tsx title="App.tsx"
import { ChatWidget, type ChatPlugin } from "@ragbits/chat";

// TicketCard is defined under "Render an event" below.
const HOST_PLUGINS: ChatPlugin[] = [{ name: "acme", renderers: { custom: { "acme.ticket": TicketCard } } }];

<ChatWidget url={AGUI_URL} plugins={HOST_PLUGINS} />
```

```python title="rb2/trip_notes/__init__.py"
from pathlib import Path

from rb2.ext import WEB_CHANNEL_ID, Extension, WebSurface

Extension("trip_notes", surfaces={WEB_CHANNEL_ID: WebSurface(ui_dir=Path(__file__).parent / "ui")})
```

Pass `plugins` a stable array, a module constant or a memo. A new array on every render re-installs the plugin set each time.

Under the second route sits `registerChatPlugin(plugin)`: it makes a plugin available by name, and the server's `ui.plugins` list decides whether it is on. The stock chat registers wheel modules at startup. For a static build, `ragbits-ui build` generates the registrations. A host that bundles the chat itself can call it directly, before mounting the widget.

## The ChatPlugin shape

```ts
interface ChatPlugin {
    name: string;
    events?: () => EventPlugin;
    renderers?: AguiRenderers;
    Ui?: ComponentType<{ ctx: ChatPluginUiContext }>;
    feature?: string;
}
```

| Field | What it does |
| --- | --- |
| `name` | The plugin's id. For an extension's web surface it must equal the extension id, because that is the name the server enables it by. |
| `events` | The fold: a factory for an `EventPlugin` that turns events into timeline items before the built-in handling sees them. Called once per conversation store. |
| `renderers` | How items are drawn. `custom[event name]` draws a `CUSTOM` event; `blocks[kind]` replaces a built-in block such as `text` or `tool`. Two more keys cover conversation lists: `conversationTitle` draws a title wherever one is listed, and `describeDependents` words the question asked when a conversation with related conversations is deleted. |
| `Ui` | A component mounted inside the widget while the plugin is active. It places controls in slots and opens overlays. |
| `feature` | An extension id this plugin follows: the plugin is active only while the server lists that id in `ui.plugins`. For a host plugin that replaces or depends on an extension's UI. |

Every field except `name` is optional. Most plugins use one or two.

## Which plugin wins

The active list is the server-enabled plugins in the order `ui.plugins` names them, followed by the host's `plugins` in array order.

| Collision | Rule |
| --- | --- |
| A host plugin and a registered plugin share a `name` | The host plugin replaces the registered one, if the host plugin is active. One whose `feature` is off displaces nothing. |
| `registerChatPlugin` called twice with one name | The last registration wins. |
| Two plugins bring a renderer for the same key | The later plugin in the list wins, so a host plugin beats an extension. |
| Two plugins fold the same event | The first plugin in the list that matches folds it. |
| Two plugins contribute a slash command with one name | The later plugin's entry is shown. |
| Two plugins set feedback or turn selection | One holder at a time: the last to set it. |
| Two plugins open a surface of the same kind | The newer one opens and the older is asked to close. |
| The stock chat receives a wheel module and has a bundled copy | On the same origin the wheel module registers last and wins. |
| A plugin name has no registered implementation after loading | The widget skips it and warns once in the browser console. A failed module import stops startup earlier. |

### Replace an extension's UI from the host

Give a host plugin the extension's id as both `name` and `feature`. It takes the place of the shipped UI and, because it follows the feature, disappears when the server turns the extension off.

```ts
const HOST_PLUGINS: ChatPlugin[] = [
    { name: "settings", feature: "settings", Ui: AcmeSettings },          // replaces the settings UI
    { name: "acme_tickets", feature: "connections", Ui: TicketShortcut }, // extra UI, only while connections is on
];
```

To drop one control rather than a whole UI, use the extension's own option where it has one: `workspace_entry=False` on connections, permissions and pets, `conversation_action=False` on files, `message_action=False` on bugreports.

## Render an event

Most plugins need only a renderer. An event the chat does not know is never dropped: it stays in the transcript as a generic item. A `custom` renderer keyed by the event's name gives it a face, with nothing else to write.

```tsx
import type { CustomItem } from "@ragbits/agui";

function TicketCard({ item }: { item: CustomItem }) {
    const { id, status } = item.data as { id: string; status: string };   // the event's value
    return <div className="rounded-lg border border-line p-3">Ticket {id}: {status}</div>;
}
```

For each item the chat looks for a renderer in this order: `blocks[kind]`, then `custom[name]`, then the built-in block, then a JSON fallback.

A renderer is a static component, mounted outside the plugin's `Ui`. When it needs the server, call `useChatPluginContext(name)` for the same context `Ui` receives. It returns `null` outside a widget. Do not keep an API client in a module-level variable: several widgets can share a page.

### Fold events, and the replay rule

Write a fold only when an event has to change conversation state, for example to update one card in place instead of adding a new one each time.

```ts
import { appendTimelineItem, sequenceKey, type CustomEvent, type EventPlugin } from "@ragbits/agui";

const ticketFold = (): EventPlugin => ({
    name: "acme.ticket",                    // the CUSTOM event name; or matches: (event) => boolean
    reduce: (conv, event) =>
        appendTimelineItem(conv, {
            kind: "custom",
            key: sequenceKey(conv, "ticket"),
            name: "acme.ticket",
            data: (event as CustomEvent).value,
        }),
});

const plugin: ChatPlugin = { name: "acme", events: ticketFold, renderers: { custom: { "acme.ticket": TicketCard } } };
```

- Plugin folds run before the built-in one, so a fold can also take over a built-in event. To pass an event on, call `reduceEntry(conv, event)`.
- `reduce` must be pure and return a new conversation. `appendTimelineItem`, `upsertTimelineItem`, `patchTimelineItem` and `sequenceKey` are the helpers the built-in fold uses.

<div class="note warn"><span class="glyph">!</span><p><b>The replay rule.</b> A conversation opened again is rebuilt from its stored events and nothing else. A plugin must therefore render the same from the event log on reload as it did live. Keep a fold's state derivable from the events alone, and never let rendering or replaying an event change data on the server.</p></div>

## The Ui context

`Ui` receives one prop, `ctx`, of type `ChatPluginUiContext`.

| Field | What it is |
| --- | --- |
| `apiUrl` | The root the server's `/api/*` routes live under. |
| `authHeaders` | Extra request headers the widget sends, when it has any. `useAuthedFetch` adds them for you. |
| `variant` | `"full"` or `"embedded"`. |
| `store` | The conversation store: the items on screen, sending, stopping. |
| `uiConfig` | The parsed `/api/config`, including every extension's `features` entry. |
| `featureConfig` | This plugin's own `features[name]` entry. `undefined` when the server has no such extension. |
| `scopes` | The permission scopes the signed-in person holds, from the [permissions](ext-permissions.html) extension. `null` while unknown; treat that as not held. |
| `readOnly` | The open conversation can be read but not continued. |
| `sharedWithMe` | The open conversation belongs to someone else. Keep owner-only controls off. |
| `openedConversation` | `{ id, replay }` for a conversation opened from history, `null` for a fresh chat. A new object on every open, so an effect keyed on it runs again. |
| `slots` | The elements a plugin renders into. See [Slots](#slots). |
| `conversationColumn` | The element holding the transcript and composer. Not a slot: measure it to centre an overlay on the conversation. |
| `shell` | The widget's registry of open surfaces. Pass it to `ShellSurface`. |
| `renderers` | The merged renderers of every active plugin. `Ui` sits outside the transcript's provider, so a view that shows timeline items wraps them in `<AguiProvider renderers={ctx.renderers} assetBaseUrl={ctx.apiUrl} assetHeaders={ctx.authHeaders}>`. |
| `openConversation(id, options?)` | Opens a conversation from history through the widget, with the server's access checks. Resolves `false` when it could not be opened. `{ messageId }` scrolls to that message and marks it briefly. |
| `listConversations()` | The conversation list as the sidebar shows it. Optional. |
| `refreshConversations()` | Reloads the conversation list after the plugin changed what its rows show. Optional. |
| `newConversation(options?)` | Starts a fresh conversation. `{ parentConversationId }` starts it as that conversation's child. Optional. |
| `conversationHref` | The host's address for a conversation (the widget's `conversationHref` prop), or `null`. |
| `onAuthError()` | Tells the widget a request was answered 401, so it shows its session-expired state. |
| `setFeedback(contribution)` | Puts thumbs under each answer. Pass `{ api, ratings, pendingRatings }`; `undefined` removes them. |
| `setSelection(contribution)` | Puts a checkbox on every turn. Pass `{ api, selected, onEnd? }`; `undefined` ends it. The widget ends it itself when the conversation changes or the person signs out, and calls `onEnd`. Refused in a read-only conversation. |
| `setMessageActions(actions)` | Adds buttons under every finished answer. Each action is `{ id, label, icon?, onSelect(messageId), isVisible?(messageId) }`. Build the list once and keep it stable. The widget drops it when the conversation changes, so set it again when `ctx` changes. |
| `setSlashCommands(commands)` | Lists commands in the composer's `/` menu. Each is `{ name, description, hint?, skill? }`; `undefined` withdraws them. The menu only offers the text: the message is sent as typed and the server acts on it. |

## Slots {#slots}

A slot is an element in the widget that a plugin renders into with a React portal. A slot is `null` while it is not on screen, and a portal into `null` renders nothing, so a control only exists where the person can reach it.

| Slot | Where | On screen | Put here |
| --- | --- | --- | --- |
| `headerActions` | The header's button row. | Both variants, while the header is shown. | An action on the open conversation: share, report, files. |
| `sidebar` | The foot of the sidebar rail, under the conversation list. | Full variant, 1024px and wider. Stays when the rail is collapsed to icons. | A workspace entry: something about the person or the deployment. One row, not a panel. |
| `menu` | The header's overflow menu. | Whenever the rail is not: the embedded variant and narrow windows. | The same workspace entry. Render into `sidebar ?? menu`. |
| `navigation` | The top of the rail, under *New conversation*. | With the rail. | One navigation control, such as a search trigger. It must read as an icon when the rail is collapsed. |
| `headerCenter` | The middle of the header. | Full variant, 640px and wider, while there is no rail. Never in the embedded header. | The same control where no rail exists. Render into `navigation ?? headerCenter` and fall back to a workspace entry. |
| `composerAbove` | A strip above the composer. | Both variants. | A notice about the next message. |
| `composerBar` | Inside the composer, beside *Attach* and before *Send*. | While the composer is. Never in a read-only conversation. | A button-sized control that shapes the next turn. A popover from it should open upward. |
| `conversationTop` | Above the transcript, below the header. Does not scroll. | Both variants. | One short line about the conversation. |
| `dock` | Right of the transcript, below the header. | Both variants. Hidden while the conversation list takes the transcript's place. | A panel that stays beside the conversation. Its content sets the width; empty, it takes none. One plugin at a time. |

A dialog needs no slot. `Ui` is mounted inside the widget's root, so an overlay it renders covers the widget and never the host page.

## The extension UI shell

Every feature's UI needs the same things: a way in, a surface to open, authenticated calls to its own routes, and a check that the feature is on. `@ragbits/chat` exports these once. This plugin adds a workspace entry that opens a panel:

```tsx title="ui/src/index.tsx"
import { useState } from "react";
import {
    ShellSurface, WorkspaceItem, WorkspacePortal, useAuthedFetch, useFeature, useRequestScope,
    type ChatPlugin, type ChatPluginUiContext,
} from "@ragbits/chat";

const parse = (raw: Record<string, unknown>) => ({ max: typeof raw.max === "number" ? raw.max : 20 });

function TripNotesUi({ ctx }: { ctx: ChatPluginUiContext }) {
    const feature = useFeature(ctx, parse);
    const request = useAuthedFetch(ctx);
    const scope = useRequestScope();
    const [open, setOpen] = useState(false);
    const [notes, setNotes] = useState<string[]>([]);

    const show = async () => {
        if (!scope) return;
        setOpen(true);
        try {
            const response = await request("/api/trip_notes", { signal: scope.signal, failure: "Trip notes unavailable" });
            setNotes(await response.json());
        } catch {
            setNotes([]);
        }
    };

    if (!feature.enabled) return null;
    return (
        <>
            <WorkspacePortal ctx={ctx}>
                <WorkspaceItem icon="bookmark" label="Trip notes" onPress={show} />
            </WorkspacePortal>
            <ShellSurface shell={ctx.shell} kind="panel" id="trip_notes.panel" open={open} onClose={() => setOpen(false)} title="Trip notes">
                <ul>{notes.slice(0, feature.config.max).map((note) => <li key={note}>{note}</li>)}</ul>
            </ShellSurface>
        </>
    );
}

const plugin: ChatPlugin = { name: "trip_notes", Ui: TripNotesUi };
export default plugin;
```

| Export | What it does |
| --- | --- |
| `useAuthedFetch(ctx)` → `(path, { signal, failure, method?, headers?, body? }) => Promise<Response>` | The way to call your own routes. Sends cookies and `ctx.authHeaders`, routes a 401 into `ctx.onAuthError`, and throws `AuthedFetchError` for any non-2xx answer. `signal` and `failure`, the error's message, are required. |
| `AuthedFetchError` | The error thrown: `status`, `response`, and `detail`, the server's own reason when it gave one. |
| `useRequestScope()` → <code>AbortController &#124; null</code> | An abort controller for the component's mounted lifetime, `null` before the first commit. Pass its `signal` to calls started from handlers, so closing a panel cancels them. |
| `apiBase(apiUrl)` | `apiUrl` without a trailing slash. |
| `featureEnabled(featureConfig)` → `boolean` | The availability rule: the entry exists and does not say `enabled: false`. |
| `useFeature(ctx, parse)` → `{ enabled, config }` | This plugin's feature. `parse` receives the raw entry, or `{}` when the feature is off, and returns your typed settings. Define `parse` outside the component. |
| `useFeatureAvailability(ctx)` → `{ has(id), config(id) }` | Reads another extension's feature, for a control that depends on it. `featureAvailability(uiConfig)` is the same without a hook. |
| `WorkspacePortal({ ctx, children })` | Renders into `sidebar ?? menu`. `workspaceSlot(ctx)` returns that element. |
| `WorkspaceItem({ icon, label, badge?, disabled?, href?, tour?, testId?, onPress? })` | One workspace row. With `href` it is a link that opens in a new tab. |
| `HeaderActionPortal({ ctx, children })` | Renders into `headerActions`. |
| `HeaderAction({ icon, label, badge?, disabled?, tone?, tour?, testId?, onPress })` | One header button. `tone="danger"` colours it as a warning action. |
| `ShellSurface({ shell, kind, id, open, onClose, title, subtitle?, footer?, dismissable?, testId?, children })` | The overlay component. See below. |
| `useOpenSurface(shell, kind)` → <code>string &#124; null</code> | The id of the surface holding a kind right now. |
| `useOpenRequest(shell, id, open)` | Lets others ask your surface to open. `open(detail)` runs when anyone calls `ctx.shell.requestOpen(id, detail)`, which returns `false` when nobody answers for `id`. |
| `useCanOpen(shell, id)` → `boolean` | Whether a plugin answers for `id`, for a link that should show only when it works. |
| `useChatPluginContext(name)` → <code>ChatPluginUiContext &#124; null</code> | The context for a renderer component. |
| `SHARE_CONVERSATION_REQUEST` | The id a sharing plugin answers with its dialog. The conversation list's *Share* calls `requestOpen` with it and `{ conversationId, title }`. |

`ctx.featureConfig` has three states. `undefined`: the server has no such extension. `{"enabled": false}`: installed, but not configured or switched off. Anything else: on, with your settings. `useFeature` folds these into `enabled`.

### Surfaces

`ShellSurface` is the one overlay, in three kinds. It is drawn where `Ui` is mounted, inside the widget.

| `kind` | Shape | For |
| --- | --- | --- |
| `panel` | A wide sheet from the right, full height. | A feature's main view. |
| `drawer` | A narrower sheet from the right, above a panel. | A form opened from a panel or a header action. |
| `modal` | A centred dialog, above both. | A short confirmation or a single form. |

- **You own `open`.** The registry in `ctx.shell` only arbitrates.
- **One surface per kind.** Opening a surface claims its kind. Whoever held that kind has its `onClose` called. Two features never show two panels, and neither needs to know the other.
- **Kinds stack.** A drawer can sit over a panel. The topmost surface owns the keyboard: Esc closes it alone and Tab stays inside it. Focus returns to the control that opened it.
- **`id` is unique per surface**, by convention `<extension id>.<surface>`.
- `dismissable={false}` stops Esc and a click outside from closing, for a form in the middle of a submit.
- Every surface is closed when the person signs out.

## An extension's ui/ package

A web surface is a small npm package inside the Python package. It can ship source for static composition and compiled files for runtime loading. `ragbits-extension new` writes it when you pass `--ui`:

```bash
uv run ragbits-extension new trip_notes --dir extensions --ui
```

```text
extensions/rb2-trip-notes/src/rb2/trip_notes/
├── __init__.py          surfaces={WEB_CHANNEL_ID: WebSurface(ui_dir=Path(__file__).parent / "ui")}
├── store.py, router.py  written too; pyproject.toml and README.md sit three levels up
└── ui/
    ├── console.html     self-contained launcher panel
    ├── package.json     "@ragbits/trip-notes", private; peers: react, react-dom, @ragbits/agui, @ragbits/agui-react, @ragbits/chat
    ├── tsconfig.json    extends channels/web/tsconfig.plugin.json, includes src
    └── src/index.tsx    export default plugin   (a ChatPlugin named "trip_notes")
```

- The entry is `src/index.tsx` and its default export is the plugin.
- `ui_dir` must hold a `package.json`; `ragbits-ui` stops with an error when it does not.
- The UI package name uses the extension ID with underscores converted to dashes. The IDs `agui`, `agui_react` and `chat` are reserved for the core web packages when using `--ui`.
- `npm run build:extensions` picks up `@ragbits/*` packages under `extensions/` that have a `build` script.
- `package.json`'s `build` script and `tsconfig.json` both point six directories up to `channels/web`. They are written for an extension that lives under `extensions/` in a checkout of the repository.
- A `surfaces` value under the web channel's id that is not a `WebSurface` stops a server that serves the web channel at boot, naming the extension.

## Build

### Install an extension without rebuilding the chat {#runtime}

[Install the wheel](extensions.html#install) in the project environment, restart the server and reload the page. The [stock chat host](operate.html#extension-upgrades) needs `"runtimeApi": 1` in its `ragbits-ui.json`. The browser loads modules before the chat replays events.

1. `GET /api/config` lists active web surfaces in `ui.plugins`. For a wheel with runtime assets, `ui.modules[id]` supplies `apiVersion` (currently `1`), a 64-character hexadecimal `digest` and a Boolean `css`.
2. The stock app fetches `api/ui-modules/<id>/<digest>/index.js` relative to the project’s API root, preserving any path prefix. If `css` is true it also loads `style.css` beside the script. The digest changes when either file changes, so a new release can use a new URL while older assets remain cached.
3. The module’s default export must be a `ChatPlugin` whose `name` matches the extension ID (`[a-z][a-z0-9_]*`). A successful load replaces a bundled implementation of that name. A plugin with no runtime module can still use its static registration.

**Trust boundary.** Install wheels only from trusted sources. Chat code runs with the page’s privileges and shares React, React DOM and the three Ragbits web packages with the host. Module assets are public and cacheable. Keep credentials and user data out of them. A [launcher panel](extension-reference.html#console) runs separately in a sandbox.

[Embedded widgets](embed.html#extension-plugins) use locally supplied plugins by default. When the stock app points at a different API origin, it can use local registrations only. Startup fails if any advertised active module has no local implementation. Allowing cross-origin API calls does not enable cross-origin module loading.

### Package a web surface {#package-ui}

Use Node 22 and npm from the repository root. After generating `trip_notes` with `--ui` above, edit the plugin and panel, then build them into the wheel.

```bash
npm --prefix channels/web install
node channels/web/scripts/build-runtime.mjs extensions/rb2-trip-notes/src/rb2/trip_notes/ui
uv build --wheel extensions/rb2-trip-notes
```

The new workspace changes `channels/web/package-lock.json`. Commit the updated lockfile with the extension. On a clean checkout with a current lockfile, use `npm --prefix channels/web ci`. To package all extension UIs together, run `npm --prefix channels/web run build:runtime` before building the Python packages.

The builder reads `ui/src/index.tsx` and writes the module under `ui/dist/runtime/`. The manifest `manifest.json` contains `{"apiVersion":1}`. The script `index.js` must be nonempty. The optional `style.css` includes the Tailwind utilities used by the extension. The server serves only the script and stylesheet. Bundle images and fonts inline or give them a separate serving route. The scaffold’s Hatch configuration includes these generated files even though Git ignores `dist/`. The panel is the separate file `ui/console.html`. Check the archive from the repository root with `uv run python -m zipfile -l dist/rb2_trip_notes-0.1.0-py3-none-any.whl`, adjusting the version if needed.

**Build order matters.** The npm library build writes to the same extension’s `dist/` and clears it first. If you also need the [React libraries](embed.html#extension-plugins), build and pack those first, then run the runtime builder immediately before packaging the wheel. An npm library build alone does not create a wheel module.

### Static composition and workspace commands

| Command | What it does |
| --- | --- |
| `ragbits-ui manifest` | Prints `{id: ui_dir}` for every installed extension that ships a web surface. |
| `ragbits-ui build` | Writes the generated files into the chat app, runs its `npm run build`, and checks the result names every extension it composed. |
| `ragbits-ui build --out DIR` | Also copies the built bundle to `DIR`, replacing what was there. This is the line an image build uses. |
| `ragbits-ui build --compose-only` | Writes the generated files and skips the npm build. |
| `npm run build:runtime` | In `channels/web`, build the runtime modules for all extension wheels. |
| `npm run build:extensions` | In `channels/web`: the library build of every `@ragbits/*` package under the repository's `extensions/`, each into its own `dist/`. For a host that imports a web surface by package name. |

The `rb2` Python package installs `ragbits-ui`. Compiling a static host requires Node and npm. Other flags of `build`: `--app-dir` builds a chat app you name, `--channel` picks one when several installed channels declare an app, `--work-dir` keeps the staged copy and its `node_modules` between builds, and `--npm` names the npm executable.

**Which app is built.** `RAGBITS_UI_APP`, when set, is the path of the chat app to build. Otherwise it is the copy the installed `rb2` package carries, and failing that `channels/web/apps/chat` in a checkout above the current directory. An app whose workspace has no `node_modules` is copied to a temporary directory and installed there first.

**What is generated.**

| File | Content |
| --- | --- |
| `ragbits-ui.plugins.json` | The composed set: `{id, path}` per extension, or `{id, package}` for one the app depends on by package name. |
| `src/plugins.gen.ts` | Imports each plugin and calls `registerChatPlugin` on it. |
| `src/plugins.gen.css` | Tailwind `@source` lines, so the classes your UI uses reach the stylesheet. |
| `dist/ragbits-ui.json` | The stock build records `runtimeApi: 1` and a `plugins` array of statically included IDs. The server checks it at boot. |

### The boot check

A server whose web channel serves a built chat (`WebChannel.set_frontend(dist)`) compares `ragbits-ui.json` with its enabled extensions before it starts serving.

| Situation | Outcome |
| --- | --- |
| The bundle omits an enabled web surface | A compatible host can load it from the wheel. Without either form the server refuses to boot. |
| The bundle contains UI for extensions this server does not enable | Fine. `ui.plugins` does not name them, so they stay off. |
| The app explicitly sets a frontend directory with no `ragbits-ui.json` | The application’s feature plan rejects it if an enabled extension requires UI. |
| The bundle lists `plugins` but lacks `runtimeApi: 1` | Every required web surface must be present in the static list. |
| A wheel has no runtime manifest | The server treats that surface as source-only. A malformed manifest, unsupported version or missing or empty script fails startup. |
| `ragbits-ui.json` cannot be read | The server refuses to boot. |
| The directory has no `index.html` | The server refuses to boot. |
| The web channel runs headless | There is no host manifest to check. The web channel still validates installed runtime modules. |

### Diagnose a missing control {#troubleshooting}

- **No plugin ID in `ui.plugins`.** Check `GET /api/config` at the project URL. Confirm the wheel is installed in the server’s environment, the feature is configured and enabled, and the extension declares a web surface. Check `ragbits logs` for startup errors.
- **The ID is listed but `ui.modules` has no entry.** Check the wheel contents and rebuild its runtime files if necessary. A static implementation may still provide the control.
- **“Could not load a chat extension.”** Inspect the browser console and requests for `index.js` and any `style.css`. A stale digest, disabled feature or unknown file returns 404. Check the proxy’s project prefix, the API origin, the module version and the default export’s name. Reload after correcting the problem. A failed download does not fall back to a bundled copy.
- **Chat works but the launcher panel is missing.** Check [console permissions and panel packaging](extension-reference.html#console). Chat modules and panels load independently.

**When to rebuild.** Rebuild the extension wheel when its UI changes. Rebuild the chat for changes to the host itself or to a source-only web surface that needs static composition. Disabling an extension or switching its feature flag requires no build.

The launcher does not run the build. It hands a built bundle to the project as `RAGBITS_FRONTEND_DIST`, and the project's main file passes that to `WebChannel.set_frontend`. [Run a project](operate.html) covers where the bundle comes from in a deployment.

<div class="next">
  <a href="extension-reference.html"><small>Previous</small>Extension reference</a>
  <a class="fwd" href="themes.html"><small>Next</small>Themes →</a>
</div>
