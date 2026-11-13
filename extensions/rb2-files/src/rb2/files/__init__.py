"""Generated files for the ragbits serving layer — a serve extension.

A file the agent *produces* for the user — a report it wrote, a spreadsheet it filled — that
outlives the reply, is downloaded by its owner, previewed page by page in the chat, and revised
into a new version. Not an artifact: an artifact (ADR 0011) is a blob linked to a transcript and
reachable by everyone the transcript reaches; a generated file is **owned**, by the person who
asked for it, and reachable by them alone — the access model the migration record preserves
(decision 17). The bytes live behind :class:`rb2.core.files.FileStorage`, the framework's
file-storage seam (decision 2), on the embedded database by default.

Installing this distribution turns the feature on. The entry point contributes the ``files/*``
tables, ``GET /api/files`` (list), ``GET /api/files/{id}`` (download) and
``GET /api/files/{id}/pages/{n}`` (preview), the conversation and tenant erasure sweeps, the
turn hooks that let a tool register a file and announce it on the wire, the read hook that lists a
conversation's files on its replay, and the chat plugin that renders the card. An application
configures it with ``app.use(files(...))``::

    from rb2.files import files
    app.use(files(storage=my_bucket, render_pages=my_renderer, retention_days=30))

and a tool registers a file with :func:`register_generated_file`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from rb2.ext import WEB_CHANNEL_ID, Data, Erasure, Extension, Server, ServerContext, Turn, WebSurface
from rb2.ext.files import FileRef, FileStorage

from .router import files_router
from .service import (
    GENERATED_EVENT,
    FileNotOwned,
    FilesHooks,
    FilesReads,
    FilesService,
    PageRenderer,
    TurnFiles,
    current_turn_files,
    generated_event,
    register_generated_file,
)
from .storage import TableFileStorage
from .store import EXTENSION_ID, SCHEMA, GeneratedFile, GeneratedFileStore, erase_conversation, erase_tenant

logger = logging.getLogger("serve")


def files(
    *,
    storage: FileStorage | None = None,
    render_pages: PageRenderer | None = None,
    retention_days: int | None = None,
    cleanup_interval_hours: float = 6.0,
    conversation_action: bool = True,
) -> Extension:
    """The generated-files extension, configured — what a host hands to ``app.use()`` (ADR 0098).

    ``storage`` is where the bytes go: any :class:`rb2.core.files.FileStorage`; ``None`` is the
    built-in table on the server's embedded database. ``render_pages`` turns a stored document
    into preview images when the registering tool did not hand any over; ``None`` means files a
    tool registers without pages have no preview. ``retention_days`` deletes files older than that
    on a sweep every ``cleanup_interval_hours`` (``None`` keeps them until their conversation is
    erased); the sweep also frees the bytes of every erased file, so it runs whether or not
    retention is set. ``conversation_action=False`` drops the header's Files action and its panel;
    the file card in the timeline stays (ADR 0248).
    """
    if retention_days is not None and (
        isinstance(retention_days, bool) or not isinstance(retention_days, int) or retention_days < 1
    ):
        raise ValueError("retention_days must be a positive integer, or None to keep files")
    if cleanup_interval_hours <= 0:
        raise ValueError("cleanup_interval_hours must be positive")
    if render_pages is not None and not callable(render_pages):
        raise TypeError("render_pages must be an async callable (see rb2.files.PageRenderer)")

    hooks = FilesHooks()
    reads = FilesReads()

    @asynccontextmanager
    async def _lifespan(ctx: ServerContext) -> AsyncIterator[FilesService]:
        db = ctx.db
        service = FilesService(
            db=db,
            storage=storage if storage is not None else TableFileStorage(db),
            render_pages=render_pages,
            retention_days=retention_days,
        )
        hooks.service = service
        reads.service = service

        async def _loop() -> None:
            interval = cleanup_interval_hours * 3600
            while True:
                await asyncio.sleep(interval)
                try:
                    result = await service.sweep()
                except Exception:
                    logger.exception("generated files cleanup pass failed")
                    continue
                if result["expired"] or result["deleted_bytes"]:
                    logger.info(
                        "generated files cleanup: expired %d file(s), freed %d stored object(s)",
                        result["expired"],
                        result["deleted_bytes"],
                    )

        task = asyncio.create_task(_loop(), name="generated-files-cleanup")
        try:
            # The service is the extension's state (ADR 0256): what the routes and `service_of` read.
            yield service
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await service.close()
            hooks.service = None
            reads.service = None

    return Extension(
        EXTENSION_ID,
        turn=Turn(hooks=hooks),
        data=Data(schema=SCHEMA, erasure=Erasure(conversation=erase_conversation, tenant=erase_tenant)),
        server=Server(
            routers=[files_router()],
            config=lambda: {
                "enabled": True,
                "previews": render_pages is not None,
                "conversation_action": bool(conversation_action),
            },
            lifespan=_lifespan,
            conversation_reads=reads,
        ),
        surfaces={WEB_CHANNEL_ID: WebSurface(ui_dir=Path(__file__).parent / "ui")},
    )


def extension() -> Extension:
    """The ``rb2.extensions`` entry point: generated files on the embedded database, no
    renderer, no retention — installed is on."""
    return files()


def service_of(app: Any) -> FilesService | None:
    """This app's :class:`FilesService`, once its lifespan has run — for an application route or
    a test that registers a file outside a turn. Read from the app's extension-state registry
    (ADR 0256); a route reaches it as ``ExtensionState("files")``."""
    return (getattr(app.state, "extension_states", None) or {}).get(EXTENSION_ID)


__all__ = [
    "EXTENSION_ID",
    "GENERATED_EVENT",
    "SCHEMA",
    "FileNotOwned",
    "FileRef",
    "FileStorage",
    "FilesService",
    "GeneratedFile",
    "GeneratedFileStore",
    "PageRenderer",
    "TableFileStorage",
    "TurnFiles",
    "current_turn_files",
    "erase_conversation",
    "erase_tenant",
    "extension",
    "files",
    "generated_event",
    "register_generated_file",
    "service_of",
]
