"""The serve-extension seam: how an installed feature distribution plugs into the core server.

A feature (feedback, shares, auth, observability, ...) ships as its own distribution and declares
one entry point in the ``rb2.extensions`` group::

    [project.entry-points."rb2.extensions"]
    feedback = "rb2.feedback:extension"

The value is a **zero-argument factory** returning an :class:`Extension`. Installing the
distribution is what turns the feature on: ``build_fastapi_app`` discovers every declared
extension at build time and wires its parts in. Everything an extension contributes is
declarative — routers, a storage :class:`rb2.db.Schema`, config — except :class:`TurnHooks`,
the one deep seam into the turn lifecycle.

Storage: the extension id doubles as its **database module id**. An extension's tables live
under ``"<id>/<table>"`` in the server's one embedded database; it writes only its own
namespace and may read every module's tables (``core/*`` included — never the reverse: core
never reads extension tables except through the :attr:`Extension.on_erase` seam).

The extension id is the feature's **only** name, everywhere: the entry-point name, the
``features[id]`` config key, the ``ui.plugins`` entry, the ``CUSTOM`` event namespace prefix,
and the disable/override key. An extension that ships UI does so as source (``ui_dir``) compiled
into the frontend bundle at deploy time (``ragbits-ui build``) — never as strings naming browser
code it hopes exists.

Ordering is by extension id (stable, alphabetical) everywhere parts are applied; an extension
must not depend on running before another.
"""

from __future__ import annotations

import importlib.metadata
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractContextManager, asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fastapi import APIRouter, FastAPI
    from rb2.db import Database, Schema, WriteView

    from .agents.base import TurnContext

logger = logging.getLogger("serve")

#: Entry-point group a feature distribution declares its extension factory under.
EXTENSION_GROUP = "rb2.extensions"

#: The one shape an extension id may take. It doubles as a Python identifier, a JSON key, a
#: ``CUSTOM`` event namespace prefix, and a filename stem — the strictest of those wins.
EXTENSION_ID_RE = re.compile(r"[a-z][a-z0-9_]*\Z")

#: Manifest a ``ragbits-ui build`` bakes into the frontend dist: which extension UIs it compiled in.
UI_MANIFEST_NAME = "ragbits-ui.json"


class TurnHooks:
    """Hooks into the turn lifecycle. Subclass and override what the extension needs; every
    default is a no-op, so an extension pays only for the phases it uses.

    Contract per phase (the guarantees each override may rely on):

    - ``before_turn`` — awaited on the stream path after the run is authorized, before the agent
      streams. Receives the app's :class:`rb2.db.Database` for its own short reads/writes. May
      stash per-turn state on ``ctx.extras[<extension id>]``. A raised exception is logged and
      swallowed: pre-turn enrichment must never fail the turn.
    - ``in_commit`` — called synchronously INSIDE the turn's persist transaction (a worker
      thread), after the core rows are written, before commit. Receives the open
      :class:`rb2.db.WriteView`, re-scoped to this extension's module id — it reads anything
      and writes only its own tables. Same atomicity as the turn: raising aborts the whole
      turn's persistence — only raise to refuse the turn. NEVER stash the view or await while
      inside it — and, because the sync signature cannot stop it, never make a **blocking** call
      either (HTTP, subprocess, sleep): the hook runs inside redb's one exclusive writer, so
      anything slow here stalls every other conversation's persistence process-wide. Classify or
      fetch in ``before_turn``/``after_commit`` and write the result here. A hook that overruns
      ``app.IN_COMMIT_BUDGET_S`` is logged *by extension id* — the hook is never interrupted, but
      the stall stops being anonymous, which it is at the database layer. Guarded by
      ``tests/test_write_discipline.py``.
    - ``after_commit`` — awaited post-commit on the still-open stream for committed,
      non-cancelled, non-errored turns; ``emit(event)`` appends AG-UI events to the response.
      Runs under the app's epilogue budget; best-effort (exceptions logged and swallowed).
    - ``augment_conversation_list`` / ``augment_conversation`` — awaited on the conversation read
      paths with the :class:`rb2.db.Database`; both return the (possibly modified) payload.
    """

    def turn_scope(self, ctx: TurnContext) -> AbstractContextManager[None]:
        """A context manager entered around the adapter stream (observability spans etc.).
        Entered in extension-id order, exited in reverse; ``ctx`` outputs (usage, model) are
        filled by exit time. Stash per-turn handles on ``ctx.extras[<extension id>]``."""
        return nullcontext()

    def on_turn_error(self, ctx: TurnContext, exc: BaseException) -> None:
        """Called when the agent run raises (before the RUN_ERROR event is emitted).
        Best-effort: exceptions are logged and swallowed."""
        return None

    async def before_turn(self, ctx: TurnContext, db: Database) -> None:
        return None

    def in_commit(self, ctx: TurnContext, txn: WriteView, turn_index: int) -> None:
        return None

    async def after_commit(self, ctx: TurnContext, turn_index: int, emit: Callable[[Any], Awaitable[None]]) -> None:
        return None

    async def augment_conversation_list(self, principal: Any, db: Database, payload: dict) -> dict:
        return payload

    async def augment_conversation(self, principal: Any, db: Database, payload: dict) -> dict:
        return payload


@dataclass
class Extension:
    """Everything one installed feature contributes to the server. See the module docstring."""

    id: str
    #: The extension's storage declaration: its tables (created at boot under the
    #: ``"<id>/..."`` namespace) and data-format version, reconciled by
    #: :func:`rb2.db.apply_schemas` in the app lifespan. Replaces the old ``sql_dir`` of
    #: ``.sql`` migrations. Extension code may read core tables; never the reverse.
    schema: Schema | None = None
    #: Called inside the erase transaction when a conversation's content is erased, with a
    #: :class:`rb2.db.WriteView` scoped to this extension: delete/scrub every row the
    #: extension keeps about ``(tenant_id, conversation_id)``. Returns ``{table: rows}`` counts
    #: for the erase report. This is how core erases data it is not allowed to touch directly.
    on_erase: Callable[[WriteView, str, str], dict[str, int]] | None = None
    routers: list[APIRouter] = field(default_factory=list)
    hooks: TurnHooks | None = None
    #: Directory of this extension's frontend-plugin **source** (a small npm package whose entry
    #: default-exports a ``ChatPlugin`` named ``id``), shipped inside the Python distribution.
    #: ``ragbits-ui build`` compiles every installed extension's ``ui_dir`` into the app bundle at
    #: deploy time; at boot the dist's manifest is checked against the resolved extensions
    #: (:func:`verify_ui_manifest`). ``/api/config``'s ``ui.plugins`` is derived from this —
    #: the ids of enabled extensions that ship UI — never hand-authored.
    ui_dir: Path | None = None
    #: Feature-config payload served under ``/api/config["features"][id]`` (``None`` -> ``{}``).
    #: Key presence is how the frontend learns the feature is on. Evaluated once at app build —
    #: this is a public, unauthenticated payload; only static capability data belongs here.
    config: Callable[[], dict] | None = None
    #: Boot-time validation / app introspection, called with the :class:`RagbitsApp` when the app
    #: is built through one (``RagbitsApp.fastapi()``); not called for a bare ``build_fastapi_app``.
    configure: Callable[[Any], None] | None = None
    #: Optional lifespan context entered inside the FastAPI lifespan (cleanup loops etc.).
    lifespan: Callable[[FastAPI], Any] | None = None


def normalize_extensions(extensions: Mapping[str, Extension]) -> dict[str, Extension]:
    """Validate an extension map and return an id-sorted copy.

    The mapping key is not an alias: it is the extension's public identity used by overrides,
    disabling, feature config, ordering, and diagnostics. Accepting a different key from the
    object's ``id`` makes those surfaces disagree, so reject it at the construction boundary.
    """
    normalized: dict[str, Extension] = {}
    for registered_id, extension in extensions.items():
        if not isinstance(extension, Extension):
            raise TypeError(f"extension {registered_id!r} is {type(extension).__name__}, not Extension")
        if not isinstance(extension.id, str) or not EXTENSION_ID_RE.fullmatch(extension.id):
            raise ValueError(
                f"extension id {extension.id!r} is not [a-z][a-z0-9_]* — the id doubles as the "
                "features key, the ui.plugins entry, and the CUSTOM event namespace prefix"
            )
        if registered_id != extension.id:
            raise ValueError(f"extension map key {registered_id!r} does not match Extension.id {extension.id!r}")
        normalized[extension.id] = extension
    return dict(sorted(normalized.items()))


def discover_extensions() -> dict[str, Extension]:
    """Load every installed ``rb2.extensions`` entry point, keyed and sorted by extension id.

    A factory that raises is a hard error — a broken installed feature must fail at boot, naming
    itself. A stale entry point whose own module was removed is skipped so an environment awaiting
    its next sync can still boot."""
    extensions: dict[str, Extension] = {}
    for ep in sorted(importlib.metadata.entry_points(group=EXTENSION_GROUP), key=lambda e: e.name):
        try:
            factory = ep.load()
        except ModuleNotFoundError as exc:
            if exc.name != ep.module.partition(".")[0]:
                raise
            logger.warning("skipping stale extension entry point %r: %s", ep.name, exc)
            continue
        extension = factory()
        if not isinstance(extension, Extension):
            raise TypeError(f"extension entry point {ep.name!r} returned {type(extension).__name__}, not Extension")
        if ep.name != extension.id:
            raise ValueError(
                f"extension entry point {ep.name!r} returned Extension.id {extension.id!r}; "
                "the entry-point name and extension id must match"
            )
        if extension.id in extensions:
            raise ValueError(f"duplicate extension id {extension.id!r} (entry point {ep.name!r})")
        extensions[extension.id] = extension
    return normalize_extensions(extensions)


def ui_extension_ids(extensions: Mapping[str, Extension]) -> list[str]:
    """The ids of extensions that ship UI — what ``/api/config`` serves as ``ui.plugins``."""
    return [ext.id for ext in extensions.values() if ext.ui_dir is not None]


def verify_ui_manifest(frontend_dir: Path, extensions: Mapping[str, Extension]) -> None:
    """Check the built frontend against the resolved extensions, at the one moment the mismatch
    is actionable: boot.

    ``ragbits-ui build`` bakes :data:`UI_MANIFEST_NAME` into the dist naming every extension UI it
    compiled in. An enabled extension that ships UI the dist has never heard of would silently
    render nothing (the old free-name wire's failure mode, demoted to a browser console line) —
    so a manifest that is missing one is a boot error naming the fix. A dist with *extra* UIs is
    fine: the server simply doesn't enable them (``ui.plugins`` is derived from the resolved set).
    A dist with no manifest predates ``ragbits-ui build``; warn rather than brick it."""
    wanted = ui_extension_ids(extensions)
    manifest_path = frontend_dir / UI_MANIFEST_NAME
    if not manifest_path.is_file():
        if wanted:
            logger.warning(
                "frontend dist %s has no %s — cannot verify it bundles the UI of: %s. "
                "Rebuild it with `ragbits-ui build`.",
                frontend_dir,
                UI_MANIFEST_NAME,
                ", ".join(wanted),
            )
        return
    try:
        bundled = set(json.loads(manifest_path.read_text())["plugins"])
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"unreadable UI manifest {manifest_path}: {exc}") from exc
    missing = [ext_id for ext_id in wanted if ext_id not in bundled]
    if missing:
        raise ValueError(
            f"frontend dist {frontend_dir} does not bundle the UI of enabled extension(s) "
            f"{missing} (it has: {sorted(bundled)}). Rebuild it with `ragbits-ui build`, or "
            "disable the extension(s) for this deployment."
        )


@asynccontextmanager
async def extension_lifespans(app: FastAPI, extensions: dict[str, Extension]) -> AsyncIterator[None]:
    """Enter every extension's lifespan (in id order), exit in reverse on shutdown."""
    from contextlib import AsyncExitStack

    async with AsyncExitStack() as stack:
        for ext in extensions.values():
            if ext.lifespan is not None:
                await stack.enter_async_context(ext.lifespan(app))
        yield
