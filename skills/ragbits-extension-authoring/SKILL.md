---
name: ragbits-extension-authoring
description: Build a ragbits v2 (package rb2) extension or provider against the rb2.ext SDK — scaffold with ragbits-extension new, declare grouped parts (Turn, Data, Server, Console, Policy, surfaces), tables with conversation and tenant Erasure, a lifespan whose yield is the extension's state, model tools and context blocks through a capability, TurnHooks phases, conversation-list reads, console permissions and tools, a web ChatPlugin surface, entry points and the conformance test. Use when creating or changing anything under extensions/rb2-*, writing a class that subclasses TurnHooks or returns Capability, adding a table with rb2.db, or promoting app code into a reusable feature.
---

# Author an extension

An **extension** is one feature under one durable **id**. The id is the entry-point name, the
`features[id]` key on `/api/config`, the storage namespace (`<id>/<table>`) and the UI plugin name,
so pick it once: `[a-z][a-z0-9_]*`. 

First decide it really is an extension: an SDK bridge is an **adapter**, a transport is a
**channel** (`ragbits-channels`), something that only fills another extension's slot is a
**provider** (below), and code for one deployment stays an **app hook** in `server.py`.

## Scaffold

```sh
uv run ragbits-extension new trip_notes --dir extensions          # store.py, router.py, __init__.py, pyproject
uv run ragbits-extension new trip_notes --ui --dir extensions     # + ui/ with a ChatPlugin
uv run ragbits-extension new okta --provider-of auth --dir extensions
```

Choose one of the first two commands. It writes `extensions/rb2-trip-notes/` with the entry point
`trip_notes = "rb2.trip_notes:extension"`, where `extension = trip_notes` (the factory called with
defaults). The root workspace includes `extensions/*`. Add `"rb2-trip-notes"` to its
`project.dependencies` and `rb2-trip-notes = { workspace = true }` to `[tool.uv.sources]`, then
run `uv sync`. Build with `uv build --wheel extensions/rb2-trip-notes`. The provider command
writes `extensions/rb2-auth-okta/src/rb2/auth_okta/__init__.py` with a factory returning
`None` until you implement the host protocol.

## Import only the SDK

Import `rb2.ext` and its submodules, `rb2.db`, and your own dependencies. Nothing else from
`rb2` (an import-linter contract fails the build). No `app.state`, no `rb2.history.*`, no
`rb2.serve.*`.

## The shape

```python
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from rb2.db import ModuleHandle, Schema
from rb2.ext import Capability, ContextBlock, Data, Erasure, Extension, Server, ServerContext, Turn
from rb2.ext.http import Db, ExtensionState, get_principal
from rb2.ext.record import CONVERSATIONS, owned_by

EXTENSION_ID = "trip_notes"

MODULE = ModuleHandle(EXTENSION_ID)
NOTES = MODULE.table("notes", key=("tenant_id", "conversation_id", "note_id"))
SCHEMA = Schema(version=1, tables=[NOTES])


def erase_conversation(view, tenant_id: str, conversation_id: str) -> dict[str, int]:
    return {NOTES.name: view.delete_prefix(NOTES, tenant_id, conversation_id)}


def erase_tenant(view, tenant_id: str) -> dict[str, int]:
    return {NOTES.name: view.delete_prefix(NOTES, tenant_id)}


def can_pin(view, principal, conversation_id):
    row = view.get(CONVERSATIONS, (principal.tenant_key, conversation_id))
    return (
        row is not None
        and row.get("status") != "deleted"
        and owned_by(row.get("user_id"), principal.user_id, allow_null_owner=principal.anonymous)
    )


class NoteIn(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


class Settings:
    def __init__(self, max_notes: int) -> None:
        self.max_notes = max_notes


router = APIRouter(prefix="/api/trip_notes")


@router.post("/{conversation_id:path}")
async def add_note(
    conversation_id: str,
    note: NoteIn,
    db: Db,
    settings: Settings = ExtensionState(EXTENSION_ID),
    principal=Depends(get_principal),
) -> dict:
    prefix = (principal.tenant_key, conversation_id)

    def store(view):
        if not can_pin(view, principal, conversation_id):
            raise HTTPException(404, "Conversation not found")
        if len(view.prefix(NOTES, *prefix)) >= settings.max_notes:
            return {"stored": False}
        note_id = uuid4().hex
        view.put(NOTES, (*prefix, note_id), {"text": note.text, "user_id": principal.user_id})
        return {"stored": True, "id": note_id}

    return await db.awrite(store, EXTENSION_ID)


class NotesCapability:
    async def for_turn(self, ctx, db) -> Capability:
        if ctx.principal is None:
            return Capability()

        def read(view):
            if not can_pin(view, ctx.principal, ctx.conversation_id):
                return []
            rows = view.prefix(NOTES, ctx.principal.tenant_key, ctx.conversation_id)
            return [row["text"] for _, row in rows if row["user_id"] == ctx.principal.user_id]

        texts = await db.aread(read)
        if not texts:
            return Capability()
        return Capability(
            context=[
                ContextBlock(
                    kind="trip_notes.pinned",
                    data=texts,
                    placement="turn",
                    render=lambda t: "Pinned notes:\n- " + "\n- ".join(t),
                )
            ]
        )


def trip_notes(*, max_notes: int = 20) -> Extension:
    settings = Settings(max_notes)

    @asynccontextmanager
    async def lifespan(ctx: ServerContext) -> AsyncIterator[Settings]:
        yield settings  # what you yield IS the extension's state

    return Extension(
        EXTENSION_ID,
        turn=Turn(capability=NotesCapability()),
        data=Data(schema=SCHEMA, erasure=Erasure(conversation=erase_conversation, tenant=erase_tenant)),
        server=Server(routers=[router], lifespan=lifespan, config=lambda: {"max_notes": max_notes}),
    )


extension = trip_notes
```

The app configures it like any shipped feature: `app.configure([trip_notes(max_notes=10)])`.

## The parts

| Group | Parts | Runs | If it fails |
| --- | --- | --- | --- |
| `Turn` | `hooks`, `capability` | every turn of every agent whose roster includes it, in roster order | enrichment never fails a turn; only `in_commit` may refuse it |
| `Data` | `schema`, `erasure`, `reserved_sdks` | schema applied at boot; erasure inside the erase transaction, id order | an erasure that raises fails the erase |
| `Server` | `routers`, `lifespan`, `lifespan_after`, `config`, `configure`, `conversation_reads` | boot and server lifetime, id order | boot error naming the extension |
| `Console` | `permissions`, `tools` | the launcher console | ids outside `admin:<id>:` refused at boot |
| `Policy` | `identity` \| `access` \| `scope_source` | every request | two contributors to one slot is a boot error; cannot be feature-flagged |
| `surfaces` | `{channel id: value}` | each added channel, at build or boot | wrong surface type is a boot error |
| `channel` | `Channel` | only for channels | see `ragbits-channels` |

Full table with every field: [references/parts.md](references/parts.md).

## Data and erasure

- Tables live under your namespace: `ModuleHandle(EXTENSION_ID).table(name, key=(...))`. Lead the key
  with `tenant_id` (and `conversation_id` for conversation-scoped rows) so erasure is a prefix delete.
- A schema **must** declare an `Erasure(conversation=..., tenant=...)`, or
  `Erasure.retained("reason", ...)` for rows that deliberately outlive a tenant erase. Each callable
  gets a `WriteView` scoped to your extension and returns `{table: rows}`.
- `Erasure(dependents=...)` names conversations that depend on this one (shown before an erase).
- Never hold a `WriteView` across an `await`. Never call something that opens its own write
  transaction inside `db.awrite(...)`; nested `begin_write` deadlocks. Factor a `_body_in(txn, ...)`
  helper and call it from both places.
- Bump `Schema(version=...)` when the table shape changes.

## State and routes

- The lifespan receives a `ServerContext` (`extension_id`, `db`, `runtime`, `background_tasks`,
  `state_of(other_id)`) and yields the state. Order lifespans with `Server(lifespan_after=("other",))`.
- Routes read `Db` and `ExtensionState(EXTENSION_ID)` from `rb2.ext.http`, and the caller with
  `Depends(get_principal)`. Scope every read and write by `principal.tenant_key`. For owner-only
  notes, check the live conversation and `owned_by` in the same snapshot as the read or the same
  write transaction as the quota check and insert. Apply the same rule to model context.
- `Server(config=lambda: {...})` publishes public, static settings as `features[id]` on
  `/api/config`. Never put secrets there.
- `Server(configure=fn)` gets the `RagbitsApp` at build time to validate settings.

## Give the model tools

```python
from rb2.ext import Capability, Turn
from rb2.ext.tools import annotate_tool, bind, describe_tools


class TripNotesTools:
    def __init__(self, db, principal, conversation_id) -> None:
        self._db, self._principal, self._conversation = db, principal, conversation_id

    @annotate_tool(title="Pin a note", read_only=False)
    async def pin_note(self, text: str) -> str:
        """Pin a short note to this conversation.

        Args:
            text: The note, one sentence.
        """
        return "pinned"


class TripNotesCapability:
    def __init__(self) -> None:
        self._tools = describe_tools(TripNotesTools, EXTENSION_ID)  # model sees trip_notes__pin_note

    async def for_turn(self, ctx, db) -> Capability:
        if ctx.principal is None:
            return Capability()
        instance = TripNotesTools(db, ctx.principal, ctx.conversation_id)
        return Capability(tools=[bind(tool, instance) for tool in self._tools])
```

- Every public `async` method is a tool; its docstring and annotations are the schema.
  `describe_tools` refuses a parameter some adapter cannot serve.
- A tool that raises becomes a tool result naming the error, not a failed turn.
- `for_turn` runs once per turn before the first token. Keep it cheap.
- `ContextBlock(kind, data, render, placement="system")`; `placement="turn"` puts it before this
  turn's user message instead of the system prompt.

## Hook into the turn

```python
from rb2.ext import Turn, TurnHooks


class TripNotesHooks(TurnHooks):
    async def before_turn(self, ctx, db) -> None:
        ctx.extras[EXTENSION_ID] = {"started": now()}  # per-turn scratch, under your id

    def in_commit(self, ctx, txn, turn_index) -> None:  # sync, inside the turn's transaction
        txn.put(TURN_LOG, (ctx.tenant_id, ctx.conversation_id, turn_index), {"agent": ctx.agent_name})

    async def after_commit(self, ctx, turn_index, emit) -> None:
        await emit(make_custom_event("trip_notes.saved", {"turn": turn_index}))
```

| Phase | Runs | If it raises |
| --- | --- | --- |
| `before_turn(ctx, db)` | before the agent streams | logged; the turn goes on |
| `turn_scope(ctx)` | context manager around the stream | — |
| `on_turn_error(ctx, exc)` | the run failed | logged |
| `on_turn_abandoned(ctx)` | the turn will not reach `after_commit` | logged |
| `in_commit(ctx, txn, turn_index)` | inside the turn's persist transaction | the turn is refused; raise only to refuse |
| `after_commit(ctx, turn_index, emit)` | after commit, under the epilogue budget | logged |

`in_commit` runs inside the one writer, synchronously: never `await`, block, or keep the view. Do slow
work in `before_turn` or `after_commit` and write its result in `in_commit`.

Conversation list and replay are reads, not turns: implement `ConversationReads`
(`augment_conversation_list`, `augment_conversation`) and pass `Server(conversation_reads=...)`.
A section's rows are **moved** out of the flat list, never copied.

## Console actions and tools

```python
from rb2.ext import Console, ConsolePermission
from rb2.ext.http import launcher_only

PERMISSIONS = (ConsolePermission("admin:trip_notes:read", "Read trip notes"),)
console_router = APIRouter(prefix="/api/console/trip_notes", dependencies=[Depends(launcher_only("trip_notes-read"))])
Extension(EXTENSION_ID, server=Server(routers=[router, console_router]), console=Console(permissions=PERMISSIONS))
```

Permission ids are `admin:<extension id>:<action>`; the launcher publishes them and relays signed calls, which `launcher_only("<id>-<action>")` admits (the shipped extensions use `evaluations-read`, `simulations-run`). Operator-callable tools go in
`Console(tools=DeclaredToolCatalog([...], ...))` from `rb2.ext.tools`.

## Ship UI into the chat

`--ui` writes `src/rb2/<id>/ui/` (`package.json` named `@ragbits/<id-with-dashes>`, `src/index.tsx`
exporting a `ChatPlugin`). Declare it: `surfaces={WEB_CHANNEL_ID: WebSurface(ui_dir=Path(__file__).parent / "ui")}`.

```tsx
import { WorkspaceItem, WorkspacePortal, type ChatPlugin, type ChatPluginUiContext } from "@ragbits/chat";

function TripNotesUi({ ctx }: { ctx: ChatPluginUiContext }) {
  if (!ctx.featureConfig) return null;          // features.trip_notes absent: the feature is off
  return (
    <WorkspacePortal ctx={ctx}>
      <WorkspaceItem icon="sparkles" label="Trip notes" onPress={() => openPanel()} />
    </WorkspacePortal>
  );
}

const plugin: ChatPlugin = { name: "trip_notes", Ui: TripNotesUi };
export default plugin;
```

A plugin has `events` (fold custom events), `renderers` (draw custom events in the transcript) and
`Ui` (placed controls; `ctx.slots`: `headerActions`, `sidebar ?? menu`, `composerAbove`,
`conversationTop`). Keep the generated `Console(panel=...)` for the launcher's optional sandboxed
panel. Its `ui/console.html` must be self-contained. Combine it with permissions and tools in
the same `Console`. The panel works independently of the chat plugin.

For a new workspace, run from the checkout root with Node 22 and npm:

```sh
npm --prefix channels/web install
node channels/web/scripts/build-runtime.mjs extensions/rb2-trip-notes/src/rb2/trip_notes/ui
uv build --wheel extensions/rb2-trip-notes
```

Commit the lockfile update. On a clean checkout use `npm --prefix channels/web ci` and
`npm --prefix channels/web run build:runtime` for all UIs. Run any library builds first because
they clear `dist/`. Verify the wheel includes `ui/dist/runtime/manifest.json`, `index.js`, any
`style.css` and the referenced panel HTML. Install it, restart the project and reload the pages.
Check `ui.modules.trip_notes` in `GET /api/config` and the panel under **Configuration → Plugins**
with `admin:features:read`. The stock chat loads same-origin modules. `ragbits-ui build` supports
static composition.

## Providers

A provider fills a slot one extension defines and never reaches core. Either an entry point under
`rb2.<host id>.<kind>` whose zero-argument factory returns the provider or `None` while unconfigured:

```toml
[project.entry-points."rb2.auth.providers"]
okta = "rb2.auth_okta:provider"
```

or a keyword on the host's factory: `feedback(sinks=[...])`, `vector_store(store=...)`,
`simulations(*targets, store=...)`, `conns.add(id, resolver=...)`.

## Test it

```python
from rb2.ext.testing import conformance
from rb2.trip_notes import extension


def test_conforms() -> None:
    assert conformance(extension, entry_point="trip_notes") == []
```

It checks the id, that tables follow an erase, console
permissions in your branch, the web surface's source exists, and channel discovery.

## Before the pull request

- [ ] Imports only `rb2.ext*`, `rb2.db` and declared dependencies.
- [ ] Every table erased per conversation and per tenant (or `Erasure.retained` with a reason).
- [ ] No `WriteView` across `await`; no write transaction opened inside `awrite`; `in_commit` is sync.
- [ ] Routes scope by `principal.tenant_key` and read state via `ExtensionState`, never `app.state`.
- [ ] `config` holds only public, static values.
- [ ] Console permissions under `admin:<id>:`.
- [ ] `conformance(...) == []` in a test; `uv run pytest` green.
- [ ] In this repo: add a card to `website/pages/extensions.md` and a page `website/pages/ext-<id>.md`, run `mise run docs:check`, and update
      the context's `CONTEXT.md` if you introduce a term.
