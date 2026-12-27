"""``ragbits-extension new <id>`` — start an extension from the canonical layout.

    ragbits-extension new notes --dir extensions            # a feature with a table, routes and erasure
    ragbits-extension new notes --dir extensions --ui       # … and interfaces for chat and the launcher
    ragbits-extension new okta --provider-of auth           # a provider for an existing extension

What it writes is a working extension, not a template to fill: an id constant, a typed factory that
is also the entry point, a table under the extension's namespace with its conversation and tenant
erasure, a router that reads the database and the extension's state through ``rb2.ext.http``,
and — with ``--ui`` — a ``ChatPlugin`` and a launcher panel. Every file builds against
``rb2.ext`` only, so the import contract holds from the first commit.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from rb2.core.extension import EXTENSION_ID_RE

_PYPROJECT = """\
[project]
name = "rb2-{dash}"
version = "0.1.0"
description = "{title} — a ragbits extension"
readme = "README.md"
requires-python = ">=3.10"
keywords = ["ragbits", "ragbits-extension"]
dependencies = ["rb2", "rb2-db", "fastapi>=0.115"]

# Links for the package's PyPI page. Fill them in before you publish.
# [project.urls]
# Documentation = "https://..."
# Source = "https://..."

[project.entry-points."rb2.extensions"]
{id} = "rb2.{id}:extension"

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build]
artifacts = ["src/rb2/*/ui/dist/runtime/*"]

[tool.hatch.build.targets.wheel]
only-include = ["src/rb2"]
sources = ["src"]

[tool.uv.sources]
rb2 = {{ workspace = true }}
rb2-db = {{ workspace = true }}
"""

_INIT = '''\
"""{title} — a ragbits extension.

Installation enables the ``{id}/notes`` table and its erasure
along with the ``/api/{id}`` routes{ui_doc}.
Configure it in the application's main file::

    from rb2.{id} import {id}

    app.configure([{id}(greeting="Hello")])
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
{ui_import}
from rb2.ext import {ext_names}

from .store import EXTENSION_ID, SCHEMA, erase_conversation, erase_tenant


@dataclass(frozen=True)
class {cls}:
    """The extension's state: what its lifespan yields and its routes read."""

    greeting: str


def {id}(*, greeting: str = "Hello") -> Extension:
    """The configured extension — hand it to ``app.configure([...])``."""
    from .router import router

    state = {cls}(greeting=greeting)

    @asynccontextmanager
    async def lifespan(ctx: ServerContext) -> AsyncIterator[{cls}]:
        yield state

    return Extension(
        EXTENSION_ID,
        data=Data(schema=SCHEMA, erasure=Erasure(conversation=erase_conversation, tenant=erase_tenant)),
        server=Server(routers=[router], lifespan=lifespan, config=lambda: {{"greeting": state.greeting}}),{ui_part}
    )


#: The entry point: installed means on, with the defaults.
extension = {id}

__all__ = ["EXTENSION_ID", "{cls}", "extension", "{id}"]
'''

_STORE = '''\
"""The ``{id}`` tables — under the extension's own namespace, erased with the conversation and the
tenant they belong to."""

from __future__ import annotations

from rb2.db import ModuleHandle, Schema, WriteView

#: The durable extension id — spelled once: the entry point, ``Extension`` and the
#: storage namespace all read it from here. Never rename it: it names tables on disk.
EXTENSION_ID = "{id}"

MODULE = ModuleHandle(EXTENSION_ID)
#: ``(tenant_id, conversation_id, note_id) -> {{"text", "user_id", "created_at"}}``
NOTES = MODULE.table("notes", key=("tenant_id", "conversation_id", "note_id"))
SCHEMA = Schema(version=1, tables=[NOTES])


def erase_conversation(view: WriteView, tenant_id: str, conversation_id: str) -> dict[str, int]:
    """Every note about one conversation."""
    return {{NOTES.name: view.delete_prefix(NOTES, tenant_id, conversation_id)}}


def erase_tenant(view: WriteView, tenant_id: str) -> dict[str, int]:
    """Every note of one tenant."""
    return {{NOTES.name: view.delete_prefix(NOTES, tenant_id)}}
'''

_ROUTER = '''\
"""``/api/{id}`` — the extension's HTTP surface."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from rb2.db import ReadView, WriteView
from rb2.ext import Principal
from rb2.ext.http import Db, ExtensionState, get_principal
from rb2.ext.record import CONVERSATIONS, now_utc, owned_by

from .store import EXTENSION_ID, NOTES

router = APIRouter(prefix="/api/{id}")


class NoteIn(BaseModel):
    conversation_id: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=2000)


@router.get("/greeting")
async def greeting(state=ExtensionState(EXTENSION_ID)) -> dict:
    return {{"greeting": state.greeting}}


def require_owner(view: ReadView, principal: Principal, conversation_id: str) -> None:
    row = view.get(CONVERSATIONS, (principal.tenant_key, conversation_id))
    if (
        row is None
        or row.get("status") == "deleted"
        or not owned_by(row.get("user_id"), principal.user_id, allow_null_owner=principal.anonymous)
    ):
        raise HTTPException(status_code=404, detail="Conversation not found")


@router.post("/notes")
async def add_note(note: NoteIn, db: Db, principal: Principal = Depends(get_principal)) -> dict:
    note_id = uuid.uuid4().hex
    row = {{"text": note.text, "user_id": principal.user_id, "created_at": now_utc().isoformat()}}

    def store(view: WriteView) -> None:
        require_owner(view, principal, note.conversation_id)
        view.put(NOTES, (principal.tenant_key, note.conversation_id, note_id), row)

    await db.awrite(store, EXTENSION_ID)
    return {{"id": note_id, **row}}


@router.get("/notes/{{conversation_id:path}}")
async def list_notes(conversation_id: str, db: Db, principal: Principal = Depends(get_principal)) -> list[dict]:
    def read(view: ReadView) -> list[dict]:
        require_owner(view, principal, conversation_id)
        rows = view.prefix(NOTES, principal.tenant_key, conversation_id)
        return [{{"id": key[-1], **value}} for key, value in rows if value.get("user_id") == principal.user_id]

    return await db.aread(read)
'''

_README = """\
# rb2-{dash}

{title} — a ragbits extension, scaffolded by `ragbits-extension new {id}`.

```python
from rb2.{id} import {id}

app.configure([{id}(greeting="Hello")])
```

| Part | What |
|---|---|
| `Data` | `{id}/notes`, erased with its conversation and its tenant |
| `Server` | `/api/{id}/greeting`, `/api/{id}/notes`; state: the configured greeting |{ui_row}
"""

_UI_PACKAGE = """\
{{
  "name": "@ragbits/{dash}",
  "version": "0.1.0",
  "type": "module",
  "private": true,
  "main": "./dist/index.js",
  "module": "./dist/index.js",
  "types": "./dist/index.d.ts",
  "exports": {{
    ".": {{ "types": "./dist/index.d.ts", "import": "./dist/index.js", "default": "./dist/index.js" }}
  }},
  "files": ["dist"],
  "scripts": {{
    "build": "node ../../../../../../channels/web/scripts/build-lib.mjs"
  }},
  "peerDependencies": {{
    "@ragbits/agui": "^2.0.0-rc.2",
    "@ragbits/agui-react": "^2.0.0-rc.2",
    "@ragbits/chat": "^2.0.0-rc.2",
    "react": "^18.0.0 || ^19.0.0",
    "react-dom": "^18.0.0 || ^19.0.0"
  }}
}}
"""

_UI_TSCONFIG = """\
{
    "extends": "../../../../../../channels/web/tsconfig.plugin.json",
    "include": ["src"]
}
"""

_UI_INDEX = """\
import {{ WorkspaceItem, WorkspacePortal, type ChatPlugin, type ChatPluginUiContext }} from "@ragbits/chat";

/** `features.{id}` — present while the extension is on. */
type {cls}Config = {{ greeting?: string }};

function {cls}Ui({{ ctx }}: {{ ctx: ChatPluginUiContext }}) {{
    const config = ctx.featureConfig as {cls}Config | undefined;
    if (!config) return null;
    return (
        <WorkspacePortal ctx={{ctx}}>
            <WorkspaceItem icon="sparkles" label={{config.greeting ?? "{title}"}} onPress={{() => undefined}} />
        </WorkspacePortal>
    );
}}

const plugin: ChatPlugin = {{ name: "{id}", Ui: {cls}Ui }};
export default plugin;
"""

_PROVIDER_PYPROJECT = """\
[project]
name = "rb2-{host_dash}-{dash}"
version = "0.1.0"
description = "{title} — a provider for the ragbits {host} extension"
readme = "README.md"
requires-python = ">=3.10"
keywords = ["ragbits", "ragbits-{host_dash}"]
dependencies = ["rb2-{host_dash}"]

# Links for the package's PyPI page. Fill them in before you publish.
# [project.urls]
# Documentation = "https://..."
# Source = "https://..."

# A provider plugs into one extension, never into core.
[project.entry-points."rb2.{host}.providers"]
{id} = "rb2.{host}_{id}:provider"

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
only-include = ["src/rb2"]
sources = ["src"]

[tool.uv.sources]
rb2-{host_dash} = {{ workspace = true }}
"""

_PROVIDER_INIT = '''\
"""{title} — a provider for the ``{host}`` extension.

Its contract is the host's: read ``rb2.{host}``'s provider protocol and implement it here. The
host discovers this factory under the ``rb2.{host}.providers`` entry-point group.
"""

from __future__ import annotations

from typing import Any


def provider() -> Any:
    """The zero-argument factory the host calls; return ``None`` while unconfigured."""
    return None
'''


def _title(ext_id: str) -> str:
    return ext_id.replace("_", " ").capitalize()


def _class_name(ext_id: str) -> str:
    return "".join(part.capitalize() for part in ext_id.split("_")) + "Settings"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    print(f"  wrote {path}")


def new_extension(ext_id: str, directory: Path, *, ui: bool) -> Path:
    """Write the extension ``ext_id`` under ``directory`` and return its distribution directory."""
    if not EXTENSION_ID_RE.fullmatch(ext_id):
        raise SystemExit(f"{ext_id!r} is not an extension id: use [a-z][a-z0-9_]*")
    dash = ext_id.replace("_", "-")
    if ui and dash in {"agui", "agui-react", "chat"}:
        raise SystemExit(f"@ragbits/{dash} is a core web package. Choose another extension id for --ui.")
    root = directory / f"rb2-{dash}"
    if root.exists():
        raise SystemExit(f"{root} already exists")
    package = root / "src" / "rb2" / ext_id
    fields = {"id": ext_id, "dash": dash, "title": _title(ext_id), "cls": _class_name(ext_id)}
    ext_names = "Data, Erasure, Extension, Server, ServerContext"
    if ui:
        ext_names = "WEB_CHANNEL_ID, Console, " + ext_names + ", WebSurface"
    _write(root / "pyproject.toml", _PYPROJECT.format(**fields))
    _write(
        root / "README.md",
        _README.format(
            **fields,
            ui_row=(
                "\n| `surfaces` | a workspace entry in the chat |"
                "\n| `Console` | a sandboxed panel on the launcher's Plugins page |"
                f"\n\nWith this package under `extensions/rb2-{dash}` in a Ragbits checkout, "
                "run these commands from the repository root with Node 22, npm and uv.\n"
                "\n```sh\n"
                "npm --prefix channels/web install\n"
                "npm --prefix channels/web run build:runtime\n"
                f"uv build --wheel extensions/rb2-{dash}\n"
                "```\n"
                "\nCommit `channels/web/package-lock.json`. Run any npm library builds before `build:runtime`. "
                "After installing the wheel, restart the project and reload the chat and console. "
                f"Check `ui.modules.{ext_id}` in `GET /api/config` and the panel under **Configuration → Plugins**."
            )
            if ui
            else "",
        ),
    )
    _write(
        package / "__init__.py",
        _INIT.format(
            **fields,
            ext_names=ext_names,
            ui_doc=" and interfaces for chat and the launcher" if ui else "",
            ui_import="from pathlib import Path\n" if ui else "",
            ui_part=(
                '\n        console=Console(panel=(Path(__file__).parent / "ui/console.html")'
                '.read_text(encoding="utf-8")),'
                '\n        surfaces={WEB_CHANNEL_ID: WebSurface(ui_dir=Path(__file__).parent / "ui")},'
            )
            if ui
            else "",
        ),
    )
    _write(package / "store.py", _STORE.format(**fields))
    _write(package / "router.py", _ROUTER.format(**fields))
    if ui:
        _write(package / "ui" / "console.html", f"<h2>{_title(ext_id)}</h2><p>Extension installed.</p>\n")
        _write(package / "ui" / "package.json", _UI_PACKAGE.format(**fields))
        _write(package / "ui" / "tsconfig.json", _UI_TSCONFIG)
        _write(package / "ui" / "src" / "index.tsx", _UI_INDEX.format(**fields))
    return root


def new_provider(provider_id: str, host: str, directory: Path) -> Path:
    """Write a provider ``provider_id`` for the extension ``host``."""
    for name, value in (("provider", provider_id), ("host", host)):
        if not EXTENSION_ID_RE.fullmatch(value):
            raise SystemExit(f"{name} {value!r} is not an id: use [a-z][a-z0-9_]*")
    dash, host_dash = provider_id.replace("_", "-"), host.replace("_", "-")
    root = directory / f"rb2-{host_dash}-{dash}"
    if root.exists():
        raise SystemExit(f"{root} already exists")
    fields = {"id": provider_id, "dash": dash, "host": host, "host_dash": host_dash, "title": _title(provider_id)}
    _write(root / "pyproject.toml", _PROVIDER_PYPROJECT.format(**fields))
    _write(root / "README.md", f"# rb2-{host_dash}-{dash}\n\n{_title(provider_id)} — a provider for `{host}`.\n")
    _write(root / "src" / "rb2" / f"{host}_{provider_id}" / "__init__.py", _PROVIDER_INIT.format(**fields))
    return root


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ragbits-extension", description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    new = commands.add_parser("new", help="start an extension (or a provider) from the canonical layout")
    new.add_argument("id", help="the extension id: [a-z][a-z0-9_]*, durable — it names tables on disk")
    new.add_argument("--dir", type=Path, default=Path("extensions"), help="where to write it (default: extensions)")
    new.add_argument("--ui", action="store_true", help="add a chat plugin and a sandboxed launcher panel")
    new.add_argument("--provider-of", metavar="EXTENSION", help="write a provider for this extension instead")
    args = parser.parse_args(argv)
    if args.provider_of:
        root = new_provider(args.id, args.provider_of, args.dir)
    else:
        root = new_extension(args.id, args.dir, ui=args.ui)
    print(f"\n{root} is ready. Add it to the root dependencies and [tool.uv.sources], then run `uv sync`.")
    return 0


if __name__ == "__main__":
    sys.exit(main())


__all__ = ["main", "new_extension", "new_provider"]
