---
title: Build an extension
eyebrow: Tutorial
lede: Add a feature to a ragbits v2 server: notes pinned to a conversation, two routes to write them, the notes handed to the model on every turn, and everything erased with the conversation. Write it in the main file first, then package it so any app can install it.
meta:
  - Needs: a ragbits v2 checkout with <code>uv sync</code> done. Nothing here calls a model.
---

<div class="note"><span class="pet" data-pet="look"></span><p>An extension builds against <code>rb2.ext</code> (and its submodules) plus <code>rb2.db</code>, and nothing else from <code>ragbits</code>. An import-linter contract holds that line, so the API you see here is the whole API.</p></div>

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
<p>The boot creates <code>notes/notes</code>. Erasure runs inside the conversation's (or tenant's) erase transaction, so the notes go in the same commit as the transcript.</p>
</li>

<li class="step">
<h2>Add routes that read the extension's state</h2>
<p>Routes never touch <code>app.state</code>. The database is the <code>Db</code> dependency, and the extension's own state is whatever its lifespan yields, reached with <code>ExtensionState(id)</code>:</p>
<pre data-lang="python" data-file="server.py"><code>from fastapi import APIRouter, Depends
from rb2.ext.http import Db, ExtensionState, get_principal


class NotesSettings:
    def __init__(self, max_notes: int) -> None:
        self.max_notes = max_notes


router = APIRouter(prefix="/api/notes")


@router.post("/{conversation_id}")
async def add_note(
    conversation_id: str,
    text: str,
    db: Db,
    settings: NotesSettings = ExtensionState(EXTENSION_ID),
    principal=Depends(get_principal),
) -> dict:
    key_prefix = (principal.tenant_key, conversation_id)
    existing = await db.aread(lambda view: list(view.prefix(NOTES, *key_prefix)))
    if len(existing) &gt;= settings.max_notes:
        return {"stored": False}
    note_id = f"{len(existing):04d}"
    await db.awrite(lambda view: view.put(NOTES, (*key_prefix, note_id), {"text": text}), EXTENSION_ID)
    return {"stored": True, "id": note_id}</code></pre>
<div class="note warn"><span class="glyph">!</span><p>Keep write callbacks synchronous and short. Never hold a write view across an <code>await</code>, and never call something that opens its own write transaction from inside <code>db.awrite</code>: nested writers deadlock.</p></div>
</li>

<li class="step">
<h2>Hand the model the notes on every turn</h2>
<p>A <b>capability</b> is what an extension gives the model for one turn: tools and context blocks. It is SDK-neutral; every adapter renders it natively.</p>
<pre data-lang="python" data-file="server.py"><code>from rb2.ext import Capability, ContextBlock


class NotesCapability:
    async def for_turn(self, ctx, db) -> Capability:
        if ctx.principal is None:
            return Capability()
        rows = await db.aread(lambda view: list(view.prefix(NOTES, ctx.principal.tenant_key, ctx.conversation_id)))
        if not rows:
            return Capability()
        texts = [value["text"] for _, value in rows]
        return Capability(
            context=[ContextBlock(kind="notes.pinned", data=texts, render=lambda t: "Pinned notes:\n- " + "\n- ".join(t))]
        )</code></pre>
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
<h2>Run it</h2>
<p>Register an agent as usual with <code>app.agent(...)</code> and run <code>uv run server.py</code>. Pin a note:</p>
<pre data-lang="bash"><code>curl -X POST "http://localhost:8100/api/notes/&lt;conversation id&gt;?text=Prefers+aisle+seats"</code></pre>
<p>The next turn in that conversation sees the note in its system prompt. Delete the conversation from the sidebar and the notes go with it.</p>
</li>

<li class="step">
<h2>Package it</h2>
<p>Generate the distribution layout and move the code in:</p>
<pre data-lang="bash"><code>uv run ragbits-extension new notes --dir extensions          # add --ui for a chat-UI surface</code></pre>
<p>That writes <code>extensions/ragbits-notes/</code>: <code>store.py</code> with the table and its erasure, <code>router.py</code>, and <code>__init__.py</code> with the factory. The <code>pyproject.toml</code> declares the entry point:</p>
<pre data-lang="toml" data-file="extensions/ragbits-notes/pyproject.toml"><code>[project.entry-points."rb2.extensions"]
notes = "ragbits_notes:extension"</code></pre>
<p>Add the distribution to the workspace and <code>uv sync</code>. Installed, the extension is on with its defaults; an app still configures it with <code>app.configure([notes(max_notes=10)])</code>.</p>
</li>

<li class="step">
<h2>Check it conforms</h2>
<p>The conformance check verifies what the mechanism relies on but cannot enforce at construction: a persistable id, tables that follow an erase, console permissions in the extension's own branch, a web surface whose source exists, and the right entry-point group.</p>
<pre data-lang="python" data-file="tests/test_notes.py"><code>from rb2.ext.testing import conformance
from ragbits_notes import notes


def test_notes_conforms():
    assert conformance(notes) == []</code></pre>
</li>

<li class="step">
<h2>Optional: ship UI into the chat</h2>
<p>With <code>--ui</code>, the package carries a <code>ChatPlugin</code> under <code>ui/</code>, compiled into the chat at image build. Nothing crosses the wire at runtime; <code>/api/config</code> lists which plugins to activate.</p>
<pre data-lang="tsx" data-file="src/ragbits_notes/ui/src/index.tsx"><code>import { WorkspaceItem, WorkspacePortal, type ChatPlugin, type ChatPluginUiContext } from "@ragbits/chat";

function NotesUi({ ctx }: { ctx: ChatPluginUiContext }) {
  if (!ctx.featureConfig) return null;   // features.notes absent: the feature is off
  return (
    &lt;WorkspacePortal ctx={ctx}&gt;
      &lt;WorkspaceItem icon="sparkles" label="Pinned notes" onPress={() =&gt; openNotes()} /&gt;
    &lt;/WorkspacePortal&gt;
  );
}

const plugin: ChatPlugin = { name: "notes", Ui: NotesUi };
export default plugin;</code></pre>
<pre data-lang="python"><code>from pathlib import Path
from rb2.ext import WEB_CHANNEL_ID, WebSurface

Extension(EXTENSION_ID, ..., surfaces={WEB_CHANNEL_ID: WebSurface(ui_dir=Path(__file__).parent / "ui")})</code></pre>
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
