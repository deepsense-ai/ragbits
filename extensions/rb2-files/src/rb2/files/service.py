"""What the extension does: register a file a tool produced, serve it to its owner, sweep it away.

Three callers, one object. A **tool** registers a file mid-turn through the ambient
:func:`register_generated_file` — it has no handle on the turn, so the turn's identity and this
service arrive through a ``ContextVar`` the extension's ``turn_scope`` installs, exactly as
``rb2.emit_artifact`` and ``rb2.current_context`` do. The **routes** download and preview on
the owner's behalf. The **sweep** runs on the extension's lifespan and deletes what retention or
an erase left behind.

Ownership is the whole access model, and it is deliberately narrower than a blob's: a generated
file is downloadable by the principal who asked for it and nobody else — not a share recipient,
not a write grantee. Decision 17 of the migration record preserves that; the read paths answer a
non-owner exactly as they answer a missing id, so the ids (which are guessable in length if not in
value) confirm nothing.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol

from ag_ui.core import CustomEvent
from rb2.db import Database
from rb2.ext import ConversationReads, TurnHooks
from rb2.ext.files import FileRef, FileStorage
from rb2.ext.record import now_utc, owned_by

from .store import EXTENSION_ID, GeneratedFile, GeneratedFileStore

if TYPE_CHECKING:
    from rb2.ext import Principal, TurnContext

logger = logging.getLogger("serve")

#: The CUSTOM event a generated file rides on — extension-id prefixed (ADR 0020, ADR 0001: the
#: ``ragbits.*`` names are reserved for core's own). Its ``value`` is :meth:`GeneratedFile.to_payload`.
GENERATED_EVENT = "files.generated"

#: A server-minted id: 32 hex characters, so a path segment that is anything else 404s before
#: the database is asked (the same guard ``/blobs/{id}`` applies to a sha).
FILE_ID_RE = re.compile(r"[0-9a-f]{32}\Z")
LEGACY_FILE_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")

_KEY_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")

#: How many tombstoned refs one sweep page hands to the storage before reading the next.
_TOMBSTONE_PAGE = 500


class PageRenderer(Protocol):
    """Turns a stored document into page images — PNG bytes, one per page, in order — for the
    inline preview. The application's, because rendering a docx or a spreadsheet needs a
    converter the framework does not ship. Runs at registration, once per file version (a
    revision is a new file), so a viewer never waits on it. Raising, or answering an empty list,
    stores the file with no preview and logs why."""

    async def __call__(self, name: str, mime_type: str, data: bytes) -> Sequence[bytes]: ...


def generated_event(file: GeneratedFile) -> CustomEvent:
    """The ``files.generated`` event for one stored file."""
    return CustomEvent(name=GENERATED_EVENT, value=file.to_payload())


def _safe_name(name: str) -> str:
    cleaned = _KEY_UNSAFE.sub("_", name.strip()).strip("._") or "file"
    return cleaned[:120]


class FileNotOwned(LookupError):
    """A parent named at registration that is not the caller's — the same non-answer the routes
    give: the tool learns nothing beyond "no such file"."""


@dataclass
class FilesService:
    """The store, the storage and the renderer, bound to one app's database."""

    db: Database
    storage: FileStorage
    render_pages: PageRenderer | None = None
    retention_days: int | None = None

    @property
    def store(self) -> GeneratedFileStore:
        return GeneratedFileStore(self.db)

    # --- registration -------------------------------------------------------------------------

    async def register(
        self,
        *,
        tenant_id: str,
        owner_user_id: str | None,
        conversation_id: str | None,
        name: str,
        data: bytes,
        mime_type: str,
        metadata: dict[str, Any] | None = None,
        pages: Sequence[bytes] | None = None,
        parent_id: str | None = None,
    ) -> GeneratedFile:
        """Store a produced file and its preview; return its record.

        ``pages`` are the preview images the producer already has (a tool that rendered them to
        review its own output); ``None`` asks the configured renderer, and no renderer means no
        preview. ``parent_id`` makes this a revision: it must name a live file of the same owner
        in the same tenant (else :class:`FileNotOwned`), and the version counts up from it.
        """
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError("data must be bytes")
        version = 1
        if parent_id is not None:
            parent = await self.store.aget(tenant_id, parent_id)
            if parent is None or parent.owner_user_id != owner_user_id:
                raise FileNotOwned(parent_id)
            version = parent.version + 1
        file_id = uuid.uuid4().hex
        owner_key = owner_user_id or ""
        ref = await self.storage.put(
            tenant_id, owner_key, f"generated/{file_id}/{_safe_name(name)}", bytes(data), content_type=mime_type
        )
        page_refs = await self._store_pages(tenant_id, owner_key, file_id, name, mime_type, bytes(data), pages)
        return await self.store.ainsert(
            tenant_id=tenant_id,
            file_id=file_id,
            owner_user_id=owner_user_id,
            conversation_id=conversation_id,
            filename=name,
            mime_type=mime_type,
            ref=ref,
            pages=page_refs,
            parent_id=parent_id,
            version=version,
            metadata=metadata,
        )

    async def _store_pages(
        self,
        tenant_id: str,
        owner_key: str,
        file_id: str,
        name: str,
        mime_type: str,
        data: bytes,
        pages: Sequence[bytes] | None,
    ) -> list[FileRef]:
        if pages is None and self.render_pages is not None:
            try:
                pages = list(await self.render_pages(name, mime_type, data))
            except Exception:
                logger.exception("page renderer failed for %r — stored without a preview", name)
                pages = None
        refs: list[FileRef] = []
        for number, image in enumerate(pages or (), start=1):
            refs.append(
                await self.storage.put(
                    tenant_id,
                    owner_key,
                    f"generated/{file_id}/pages/{number}.png",
                    bytes(image),
                    content_type="image/png",
                )
            )
        return refs

    # --- the owner's reads ----------------------------------------------------------------------

    async def owned(self, principal: Principal, file_id: str) -> GeneratedFile | None:
        """The file, if it is the caller's — ``None`` for a missing id *and* for someone else's,
        indistinguishably: confirming that a file exists would leak what other people generated."""
        if LEGACY_FILE_ID_RE.fullmatch(file_id):
            file_id = file_id.replace("-", "")
        elif not FILE_ID_RE.fullmatch(file_id):
            return None
        file = await self.store.aget(principal.tenant_key, file_id)
        if file is None or not owned_by(file.owner_user_id, principal.user_id, allow_null_owner=principal.anonymous):
            return None
        return file

    async def download(self, principal: Principal, file_id: str) -> tuple[GeneratedFile, bytes] | None:
        file = await self.owned(principal, file_id)
        if file is None:
            return None
        data = await self.storage.get(file.ref)
        if data is None:
            # The row outlived its bytes (a storage the application emptied by hand): to the
            # caller that is a missing file, and the log says why.
            logger.warning("generated file %s has a row but no bytes at %r", file_id, file.ref.key)
            return None
        return file, data

    async def page(self, principal: Principal, file_id: str, page: int) -> bytes | None:
        file = await self.owned(principal, file_id)
        if file is None or page < 1 or page > file.page_count:
            return None
        ref = await self.store.apage_ref(principal.tenant_key, file.file_id, page)
        return await self.storage.get(ref) if ref is not None else None

    async def list_conversation(self, principal: Principal, conversation_id: str) -> list[GeneratedFile]:
        """The files a conversation produced *for this caller*: owner-only, like every read here.
        A recipient the conversation was shared with sees an empty list, not a 404 — there is no
        answer to disclose, only rows to omit."""
        files = await self.store.alist_for_conversation(principal.tenant_key, conversation_id)
        return [f for f in files if owned_by(f.owner_user_id, principal.user_id, allow_null_owner=principal.anonymous)]

    async def list_mine(self, principal: Principal, *, limit: int = 100) -> list[GeneratedFile]:
        return await self.store.alist_for_owner(principal.tenant_key, principal.user_id, limit=limit)

    # --- cleanup ---------------------------------------------------------------------------------

    async def sweep(self, *, now: datetime | None = None) -> dict[str, int]:
        """One cleanup pass: expire what retention allows, then hand every tombstoned ref to the
        storage. Returns ``{"expired": n, "deleted_bytes": m}``. Safe to run at any time and
        idempotent — a ref the storage no longer has is a no-op delete."""
        expired = 0
        if self.retention_days is not None:
            cutoff = (now or now_utc()) - timedelta(days=self.retention_days)
            expired = await asyncio.to_thread(self.store.delete_expired, cutoff)
        deleted = 0
        while True:
            refs = await asyncio.to_thread(self.store.take_tombstones, limit=_TOMBSTONE_PAGE)
            cleared = 0
            for ref in refs:
                try:
                    await self.storage.delete(ref)
                except Exception:
                    # Left tombstoned: the next sweep tries again. A storage outage must not
                    # forget bytes it was told to drop.
                    logger.exception("could not delete stored bytes %r — will retry next sweep", ref.key)
                    continue
                await asyncio.to_thread(self.store.clear_tombstone, ref)
                cleared += 1
            deleted += cleared
            # Another page only when this one was full *and* moved: a page of refusals must end
            # the pass, not spin on it.
            if cleared == 0 or len(refs) < _TOMBSTONE_PAGE:
                break
        return {"expired": expired, "deleted_bytes": deleted}


# --- the ambient turn seam --------------------------------------------------------------------------


@dataclass
class TurnFiles:
    """What one turn can reach: the service, the turn, and what it registered so far."""

    service: FilesService
    ctx: TurnContext
    registered: list[GeneratedFile] = field(default_factory=list)


_current: contextvars.ContextVar[TurnFiles | None] = contextvars.ContextVar("ragbits_files_turn", default=None)


def current_turn_files() -> TurnFiles | None:
    """The turn's file seam, or ``None`` outside a served turn (or when the extension is not in
    this agent's roster)."""
    return _current.get()


async def register_generated_file(
    name: str,
    data: bytes,
    mime_type: str,
    *,
    metadata: dict[str, Any] | None = None,
    pages: Sequence[bytes] | None = None,
    parent_id: str | None = None,
) -> GeneratedFile:
    """Register a file the running tool produced, for the user this turn runs for.

    Call from agent tool code during a served turn::

        from rb2.files import register_generated_file
        stored = await register_generated_file("report.docx", data, DOCX, pages=images)
        return f"Created {stored.filename}: {stored.download_url}"

    The owner is the turn's principal (the person who asked), the conversation is the turn's, and
    the file is announced on the wire as a ``files.generated`` event once the turn commits. Outside
    a served turn this raises — unlike ``emit_artifact``, there is nothing sensible to do with a
    file and no owner to give it to.
    """
    turn = _current.get()
    if turn is None:
        raise RuntimeError(
            "register_generated_file() called outside a served turn, "
            "or the files extension is not in this agent's roster"
        )
    ctx = turn.ctx
    owner = ctx.principal.user_id if ctx.principal is not None else None
    stored = await turn.service.register(
        tenant_id=ctx.tenant_id,
        owner_user_id=owner,
        conversation_id=ctx.conversation_id,
        name=name,
        data=data,
        mime_type=mime_type,
        metadata=metadata,
        pages=pages,
        parent_id=parent_id,
    )
    turn.registered.append(stored)
    return stored


class FilesHooks(TurnHooks):
    """Installs the turn seam around the stream and announces what it registered after commit.

    ``turn_scope`` runs in the task that iterates the adapter stream, so a ``ContextVar`` set on
    entry is visible to every tool the run calls and to tasks the run spawns. The registered list
    is also parked on ``ctx.extras["files"]`` because ``after_commit`` runs after the scope has
    exited.
    """

    def __init__(self) -> None:
        self.service: FilesService | None = None

    @contextlib.contextmanager
    def _scope(self, ctx: TurnContext) -> Iterator[None]:
        if self.service is None:
            yield
            return
        turn = TurnFiles(service=self.service, ctx=ctx)
        ctx.extras[EXTENSION_ID] = turn
        token = _current.set(turn)
        try:
            yield
        finally:
            _current.reset(token)

    def turn_scope(self, ctx: TurnContext) -> AbstractContextManager[None]:
        return self._scope(ctx)

    async def after_commit(self, ctx: TurnContext, turn_index: int, emit: Callable[[Any], Awaitable[None]]) -> None:
        """Announce each file registered this turn as a live ``files.generated`` event — after the
        turn is on record. Registration itself happens earlier and can outlive a dropped turn or
        race with erasure. Live only, as
        every post-commit event is: a replay lists the conversation's files through
        ``GET /api/files`` instead."""
        turn = ctx.extras.get(EXTENSION_ID)
        if not isinstance(turn, TurnFiles):
            return
        for file in turn.registered:
            await emit(generated_event(file))


class FilesReads(ConversationReads):
    """Lists the owner's generated files on the replay payload — the extension's read hook
    (``Server.conversation_reads``, ADR 0257). ``service`` is set by the lifespan, like
    :attr:`FilesHooks.service`."""

    def __init__(self) -> None:
        self.service: FilesService | None = None

    async def augment_conversation(self, principal: Any, db: Database, payload: dict) -> dict:
        """List the owner's generated files on the replay payload (``files``), for channels that
        read it. The chat plugin fetches the same list through the route."""
        if self.service is None or not payload.get("owned"):
            return payload
        files = await self.service.list_conversation(principal, payload["conversation_id"])
        payload["files"] = [f.to_payload() for f in files]
        return payload


__all__ = [
    "FILE_ID_RE",
    "GENERATED_EVENT",
    "FileNotOwned",
    "FilesHooks",
    "FilesReads",
    "FilesService",
    "PageRenderer",
    "TurnFiles",
    "current_turn_files",
    "generated_event",
    "register_generated_file",
]
