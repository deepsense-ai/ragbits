---
title: Build an extension
eyebrow: Tutorial
lede: Pin notes to a conversation, include them in the owner's next turn and erase them with the conversation. Test the extension locally, then package it for other apps.
meta:
  - Needs: a ragbits v2 checkout with <code>uv sync</code> done. The optional chat UI build also needs Node 22 and npm. Nothing here calls a model.
---

<div class="note"><span class="pet" data-pet="look"></span><p>An extension builds against <code>rb2.ext</code> (and its submodules) plus <code>rb2.db</code>, and nothing else from <code>rb2</code>. An import-linter contract holds that line, so the API you see here is the whole API.</p></div>

<ol class="steps">
<li class="step">
<h2>Declare the data and its erasure</h2>
<p>An extension owns tables under its own namespace. Every table must say how it is erased with a conversation and with a tenant:</p>
<pre data-lang="python" data-file="server.py"><code>from rb2.db import ModuleHandle, Schema

EXTENSION_ID = "notes"   # durable: it names tables on disk, the entry point and features[id]

MODULE = ModuleHandle(EXTENSION_ID)
NOTES = MODULE.table("notes", key=("tenant_id", "conversation_id", "note_id"))
SCHEMA = Schema(version=1, tables=[NOTES])


def erase_conversation(view, tenant_id: str, conversation_id: str) -> dict[str, int]:
    return {NOTES.name: view.delete_prefix(NOTES, tenant_id, conversation_id)}


def erase_tenant(view, tenant_id: str) -> dict[str, int]:
    return {NOTES.name: view.delete_prefix(NOTES, tenant_id)}</code></pre>
<p>At startup the server creates <code>notes/notes</code>. Erasure runs inside the conversation's (or tenant's) erase transaction, so the notes go in the same commit as the transcript.</p>
</li>

<li class="step">
<h2>Add routes that read the extension's state</h2>
<p>Only the owner can pin notes. Look up the conversation under the caller’s tenant and use <code>owned_by</code> to check the user. An anonymous principal can access ownerless conversations when authentication is disabled. Return the same 404 for a missing, deleted or inaccessible conversation.</p>
<pre data-lang="python" data-file="server.py"><code>from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from rb2.ext.http import Db, ExtensionState, get_principal
from rb2.ext.record import CONVERSATIONS, owned_by


def can_pin(view, principal, conversation_id):
    row = view.get(CONVERSATIONS, (principal.tenant_key, conversation_id))
    return row is not None and row.get("status") != "deleted" and owned_by(
        row.get("user_id"), principal.user_id, allow_null_owner=principal.anonymous
    )


class NoteIn(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


class NotesSettings:
    def __init__(self, max_notes: int) -> None:
        self.max_notes = max_notes


router = APIRouter(prefix="/api/notes")


@router.post("/{conversation_id:path}")
async def add_note(
    conversation_id: str,
    note: NoteIn,
    db: Db,
    settings: NotesSettings = ExtensionState(EXTENSION_ID),
    principal=Depends(get_principal),
) -> dict:
    prefix = (principal.tenant_key, conversation_id)

    def store(view):
        if not can_pin(view, principal, conversation_id):
            raise HTTPException(404, "Conversation not found")
        if len(view.prefix(NOTES, *prefix)) &gt;= settings.max_notes:
            return {"stored": False}
        note_id = uuid4().hex
        view.put(NOTES, (*prefix, note_id), {"text": note.text, "user_id": principal.user_id})
        return {"stored": True, "id": note_id}

    return await db.awrite(store, EXTENSION_ID)</code></pre>
<p><code>Db</code> supplies the database and <code>ExtensionState</code> supplies the settings yielded by the lifespan. The ownership check, limit check and insert share one write transaction. Two simultaneous requests cannot both claim the last slot, and an erase cannot run between the check and the insert.</p>
<div class="note warn"><span class="glyph">!</span><p>Keep read and write callbacks synchronous and short. Materialize results inside the callback. Returning a generator or awaitable raises <code>TypeError</code> and rolls back a write. Never hold a write view across an <code>await</code>. Pass the existing <code>WriteView</code> to helpers. Opening a second write on the same database inside the callback raises <code>RuntimeError</code>. A synchronous <code>on_commit</code> hook can start a separate transaction once the first one has committed.</p></div>
</li>

<li class="step">
<h2>Hand the model the notes on every turn</h2>
<p>A <b>capability</b> is what an extension gives the model for one turn: tools and context blocks. It is SDK-neutral; every adapter renders it natively.</p>
<pre data-lang="python" data-file="server.py"><code>from rb2.ext import Capability, ContextBlock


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
            context=[ContextBlock(
                kind="notes.pinned", data=texts, placement="turn",
                render=lambda t: "Pinned notes:\n- " + "\n- ".join(t),
            )]
        )</code></pre>
<p>Check ownership and read the caller’s notes in one snapshot. A shared conversation does not grant access to someone else’s notes. <code>placement="turn"</code> keeps user-written text with the turn, outside the system prompt.</p>
<p><code>for_turn</code> runs once per turn, after the hooks and before the first token, so keep it cheap.</p>
</li>

<li class="step">
<h2>Assemble the extension</h2>
<p>An extension is an id and its parts, grouped by who consumes them. The factory's keyword arguments are its configuration:</p>
<pre data-lang="python" data-file="server.py"><code>from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import rb2
from rb2.ext import Data, Erasure, Extension, Server, ServerContext, Turn


def notes(*, max_notes: int = 20) -> Extension:
    settings = NotesSettings(max_notes=max_notes)

    @asynccontextmanager
    async def lifespan(ctx: ServerContext) -> AsyncIterator[NotesSettings]:
        yield settings   # becomes this extension's state

    return Extension(
        EXTENSION_ID,
        turn=Turn(capability=NotesCapability()),
        data=Data(schema=SCHEMA, erasure=Erasure(conversation=erase_conversation, tenant=erase_tenant)),
        server=Server(routers=[router], lifespan=lifespan, config=lambda: {"max_notes": max_notes}),
    )


app = rb2.create_app()
app.configure([notes(max_notes=10)])</code></pre>
<ul>
<li><code>Turn(capability=...)</code> runs on every turn of every agent whose roster includes <code>notes</code>.</li>
<li><code>Data(...)</code> creates the table at boot and erases it with conversations and tenants.</li>
<li><code>Server(...)</code> mounts the router, enters the lifespan once the database is open, and publishes <code>{"max_notes": 10}</code> as <code>features.notes</code> on <code>/api/config</code>.</li>
</ul>
</li>

<li class="step">
<h2>Try it without a model</h2>
<p>Append this smoke test to <code>server.py</code> and run <code>uv run server.py</code> from the checkout. The test starts only the notes extension, creates a temporary database and supplies a test identity. Keep the fixture writes and identity override out of the deployed app.</p>
<pre data-lang="python" data-file="server.py"><code>if __name__ == "__main__":
    from pathlib import Path
    from tempfile import TemporaryDirectory

    from fastapi.testclient import TestClient
    from rb2.db import Database
    from rb2.ext import Principal

    with TemporaryDirectory() as directory:
        db = Database.open(Path(directory) / "test.redb")
        api = app.fastapi(db_factory=lambda: db, extensions={"notes": notes(max_notes=1)})
        api.dependency_overrides[get_principal] = lambda: Principal(user_id="alice", tenant_key="demo")
        with TestClient(api) as client:
            with db.write_sync() as view:
                view.put(CONVERSATIONS, ("demo", "trip"), {"user_id": "alice"})
                view.put(CONVERSATIONS, ("demo", "other"), {"user_id": "bob"})
            body = {"text": "Prefers aisle seats"}
            assert client.post("/api/notes/other", json=body).status_code == 404
            assert client.post("/api/notes/trip", json=body).json()["stored"]
            assert client.post("/api/notes/trip", json=body).json() == {"stored": False}
            print("Owner and limit checks passed")</code></pre>
<p>In an app with an agent, pin a note after the conversation’s first committed turn. The next turn can use the note if the agent’s roster includes <code>notes</code>.</p>
</li>

<li class="step">
<h2>Package it</h2>
<p>Run the generator once. Add <code>--ui</code> to this command if you want a web surface.</p>
<pre data-lang="bash"><code>uv run ragbits-extension new notes --dir extensions</code></pre>
<p>The distribution is <code>extensions/rb2-notes/</code>. Its wheel includes <code>src/rb2/notes/</code> under the shared <code>rb2</code> package. The generator declares the factory in <code>pyproject.toml</code>:</p>
<pre data-lang="toml" data-file="extensions/rb2-notes/pyproject.toml"><code>[project.entry-points."rb2.extensions"]
notes = "rb2.notes:extension"</code></pre>
<p>The scaffold ships a greeting and sample routes. To keep the tutorial’s limit and model context, adapt the files under <code>src/rb2/notes/</code>:</p>
<ul>
<li>Keep the generated <code>store.py</code>. It already defines the table and both erase callbacks.</li>
<li>Replace <code>router.py</code> with the routes and capability from steps 2 and 3. Add <code>from .store import EXTENSION_ID, NOTES</code>.</li>
<li>Replace <code>__init__.py</code> with the imports and factory from step 4, stopping before <code>app =</code>. Replace <code>import rb2</code> there with the imports below, then append <code>extension = notes</code> after the factory. For <code>--ui</code>, retain both generated keywords, <code>console=</code> and <code>surfaces=</code>, and their imports. The last step shows them together.</li>
</ul>
<pre data-lang="python" data-file="src/rb2/notes/__init__.py"><code>from .router import NotesCapability, NotesSettings, router
from .store import EXTENSION_ID, SCHEMA, erase_conversation, erase_tenant</code></pre>
<p>In the root <code>pyproject.toml</code>, add <code>"rb2-notes"</code> to <code>project.dependencies</code> and <code>rb2-notes = { workspace = true }</code> under <code>[tool.uv.sources]</code>. The workspace already includes <code>extensions/*</code>. Run <code>uv sync</code>. For a server-only extension, run <code>uv build --wheel extensions/rb2-notes</code> now. With <code>--ui</code>, build the browser assets first as shown in the last step.</p>
<p>In the application replace the inline definitions with <code>from rb2.notes import notes</code> and keep <code>import rb2</code>, <code>app = rb2.create_app()</code> and <code>app.configure([notes(max_notes=10)])</code>. Use a fresh database for this exercise. The packaged extension has a different schema owner from the inline version.</p>
</li>

<li class="step">
<h2>Check it conforms</h2>
<p>Run <code>uv run pytest tests/test_notes.py</code> to check the id, erasure declaration, permission names and optional UI manifest.</p>
<pre data-lang="python" data-file="tests/test_notes.py"><code>from rb2.ext.testing import conformance
from rb2.notes import extension


def test_notes_conforms():
    assert conformance(extension, entry_point="notes") == []</code></pre>
</li>

<li class="step">
<h2>Optional chat and launcher UI</h2>
<p>The generator creates two independent interfaces. The chat plugin runs in the chat page. The launcher renders <code>ui/console.html</code> in a sandbox on <b>Configuration → Plugins</b>. Keep the panel self-contained. Its default text is “Extension installed.”</p>
<p>Replace the sample greeting UI with the following entry for the notes feature. It stays disabled until you connect a click handler.</p>
<pre data-lang="tsx" data-file="src/rb2/notes/ui/src/index.tsx"><code>import { WorkspaceItem, WorkspacePortal, type ChatPlugin, type ChatPluginUiContext } from "@ragbits/chat";

function NotesUi({ ctx }: { ctx: ChatPluginUiContext }) {
  if (!ctx.featureConfig) return null;   // features.notes absent: the feature is off
  return (
    &lt;WorkspacePortal ctx={ctx}&gt;
      &lt;WorkspaceItem icon="sparkles" label="Pinned notes" disabled /&gt;
    &lt;/WorkspacePortal&gt;
  );
}

const plugin: ChatPlugin = { name: "notes", Ui: NotesUi };
export default plugin;</code></pre>
<p>Keep these imports at the top of <code>src/rb2/notes/__init__.py</code> and add both keywords inside the existing <code>Extension(...)</code> call in <code>notes()</code>.</p>
<pre data-lang="python"><code>from pathlib import Path
from rb2.ext import WEB_CHANNEL_ID, Console, WebSurface</code></pre>
<pre data-lang="python"><code>        console=Console(panel=(Path(__file__).parent / "ui/console.html").read_text(encoding="utf-8")),
        surfaces={WEB_CHANNEL_ID: WebSurface(ui_dir=Path(__file__).parent / "ui")},</code></pre>
<p>From the checkout root, update the npm workspace lockfile for the new package, compile its chat module and build the wheel.</p>
<pre data-lang="bash"><code>npm --prefix channels/web install
node channels/web/scripts/build-runtime.mjs extensions/rb2-notes/src/rb2/notes/ui
uv build --wheel extensions/rb2-notes</code></pre>
<p>In a separate project, install the resulting wheel with <code>uv add /path/to/rb2_notes-0.1.0-py3-none-any.whl</code>. Restart the project and reload both pages. In the stock chat, check for <b>Pinned notes</b> under Workspace and for <code>ui.modules.notes</code> in <code>GET /api/config</code>. In the console, open <b>Plugins → notes panel</b> with <code>admin:features:read</code>. See <a href="chat-plugins.html#troubleshooting">Troubleshooting</a> if either interface is missing.</p>
</li>
</ol>

## Where next

- [Tools for the model](extension-reference.html#tools-for-the-model): give the model a tool instead of a context block.
- [Turn hooks](extension-reference.html#turn-hooks): act before, inside and after a turn's commit.
- [Console](extension-reference.html#console): operator actions and tools.
- [Agent skills](skills.html): the `ragbits-extension-authoring` skill walks a coding agent through all of this.

<div class="next">
  <a href="ext-otel.html"><small>Previous</small>otel</a>
  <a class="fwd" href="extension-reference.html"><small>Next</small>Extension reference →</a>
</div>
