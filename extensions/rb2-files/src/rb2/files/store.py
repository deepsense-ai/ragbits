"""The record of every generated file: who owns it, which conversation it came from, where its
bytes are. This extension owns the ``files/*`` tables; core never touches them — conversation and
tenant erasure reach them only through the extension's ``on_erase`` / ``on_tenant_erase`` seams.

The bytes are *not* here. They live behind :class:`rb2.core.files.FileStorage`, and a row keeps
the :class:`~rb2.core.files.FileRef` the storage handed back; the same goes for every rendered
page. What is here is the ownership and the lineage — a revision is a new file with a new id that
names its parent, so a stored file and its pages never change once written (which is what lets the
routes serve them as immutable).

Deleting a file is two steps in two places: the row goes inside a write transaction (an erase, a
retention sweep), and the bytes go through the storage's async ``delete`` — which cannot run inside
a redb transaction. So the transaction leaves a **tombstone** naming each ref, and the sweep
(:meth:`GeneratedFileStore.take_tombstones`) hands them to the storage afterwards. The built-in
table storage can also be deleted in place. Tenant erasure keeps the tombstones, so pending cleanup
for an external backend survives it, and advances an erase epoch that a write begun before the
erasure is refused against (ADR 0278).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from rb2.db import Context, Database, KeyColumn, ModuleHandle, ReadView, Schema, WriteView, pack_key
from rb2.ext.files import FileRef
from rb2.ext.record import CONVERSATIONS, now_utc, to_us

#: The extension id — durable, spelled once (ADR 0020): the entry point, ``Extension.id``, the
#: storage module handle, the ``features`` key and the UI plugin name all read it.
EXTENSION_ID = "files"
FILES_MODULE = ModuleHandle(EXTENSION_ID)

# -> {owner_user_id, conversation_id, filename, mime_type, size, page_count, parent_id, version,
#     metadata, created_at, ref}
GENERATED = FILES_MODULE.table("generated_files", key=("tenant_id", "file_id"))
# (index) -> {} — one owner's files, oldest first. Maintained ONLY by GeneratedFileStore.
BY_OWNER = FILES_MODULE.table(
    "generated_by_owner",
    key=("tenant_id", "owner_user_id", KeyColumn("created_at_us", "int"), "file_id"),
    replicate=False,
)
# (index) -> {} — the files a conversation produced; the erase sweep and the per-conversation list.
BY_CONV = FILES_MODULE.table("generated_by_conv", key=("tenant_id", "conversation_id", "file_id"), replicate=False)
# (index) -> {} — every file by age, across tenants: the retention sweep's scan.
BY_CREATED = FILES_MODULE.table(
    "generated_by_created", key=(KeyColumn("created_at_us", "int"), "tenant_id", "file_id"), replicate=False
)
# -> {ref} — one rendered page image, 1-based.
PAGES = FILES_MODULE.table("generated_pages", key=("tenant_id", "file_id", KeyColumn("page", "int")))
# -> {ref} — bytes the storage still holds for a row that is gone; swept by the cleanup.
TOMBSTONES = FILES_MODULE.table("tombstones", key=("tenant_id", "owner_id", "key"), replicate=False)
# -> {content_type, size, data} — the built-in table storage's bytes (see ``storage.py``).
BYTES = FILES_MODULE.table("bytes", key=("tenant_id", "owner_id", "key"), replicate=False)

EPOCHS = FILES_MODULE.table("epochs", key=("tenant_id", "scope"))
INTENTS = FILES_MODULE.table("intents", key=("tenant_id", "file_id"), replicate=False)

SCHEMA = Schema(version=1, tables=[GENERATED, BY_OWNER, BY_CONV, BY_CREATED, PAGES, TOMBSTONES, BYTES, EPOCHS, INTENTS])


def _ref_to_row(ref: FileRef) -> dict[str, Any]:
    return asdict(ref)


def _ref_from_row(row: dict[str, Any]) -> FileRef:
    return FileRef(
        tenant_id=row["tenant_id"],
        owner_id=row["owner_id"],
        key=row["key"],
        content_type=row["content_type"],
        size=int(row["size"]),
    )


@dataclass(frozen=True)
class GeneratedFile:
    """A stored file's record, without its bytes. ``metadata`` is the application's — the format
    it was built in, the source it was built from, an export id — carried opaquely and returned
    as stored; the extension reads nothing in it."""

    file_id: str
    tenant_id: str
    owner_user_id: str | None
    conversation_id: str | None
    filename: str
    mime_type: str
    size: int
    page_count: int
    version: int
    parent_id: str | None
    created_at: datetime
    ref: FileRef
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def download_url(self) -> str:
        """The relative download path — the browser resolves it against its API origin, like a
        blob's ``/blobs/{id}``."""
        return f"/api/files/{self.file_id}"

    def page_url(self, page: int) -> str:
        return f"/api/files/{self.file_id}/pages/{page}"

    @property
    def page_urls(self) -> list[str]:
        return [self.page_url(page) for page in range(1, self.page_count + 1)]

    def to_payload(self) -> dict[str, Any]:
        """The wire shape — what ``files.generated`` carries and what ``GET /api/files`` lists.
        Identical on both, so the card renders the same live and from a listing."""
        return {
            "file_id": self.file_id,
            "name": self.filename,
            "mime_type": self.mime_type,
            "size": self.size,
            "page_count": self.page_count,
            "version": self.version,
            "parent_id": self.parent_id,
            "conversation_id": self.conversation_id,
            "download_url": self.download_url,
            "page_urls": self.page_urls,
            "created_at": self.created_at.isoformat(),
            "metadata": dict(self.metadata),
        }


def _to_file(tenant_id: str, file_id: str, row: dict[str, Any]) -> GeneratedFile:
    return GeneratedFile(
        file_id=file_id,
        tenant_id=tenant_id,
        owner_user_id=row.get("owner_user_id"),
        conversation_id=row.get("conversation_id"),
        filename=row["filename"],
        mime_type=row["mime_type"],
        size=int(row["size"]),
        page_count=int(row.get("page_count", 0)),
        version=int(row.get("version", 1)),
        parent_id=row.get("parent_id"),
        created_at=row["created_at"],
        ref=_ref_from_row(row["ref"]),
        metadata=dict(row.get("metadata") or {}),
    )


def _tombstone(txn: WriteView, ref: FileRef) -> None:
    txn.put(TOMBSTONES, (ref.tenant_id, ref.owner_id, ref.key), {"ref": _ref_to_row(ref)})


def _delete_file_in(txn: WriteView, tenant_id: str, file_id: str) -> dict[str, int]:
    """Remove one file's rows and tombstone its bytes. ``{table: rows}`` for the caller's report."""
    row = txn.get(GENERATED, (tenant_id, file_id))
    if row is None:
        return {}
    counts = {GENERATED.name: 1}
    txn.delete(GENERATED, (tenant_id, file_id))
    created_us = to_us(row["created_at"])
    txn.delete(BY_OWNER, (tenant_id, row.get("owner_user_id") or "", created_us, file_id))
    txn.delete(BY_CREATED, (created_us, tenant_id, file_id))
    if row.get("conversation_id") is not None:
        txn.delete(BY_CONV, (tenant_id, row["conversation_id"], file_id))
    _tombstone(txn, _ref_from_row(row["ref"]))
    pages = txn.prefix(PAGES, tenant_id, file_id)
    for key, page in pages:
        _tombstone(txn, _ref_from_row(page["ref"]))
        txn.delete(PAGES, key)
    counts[PAGES.name] = len(pages)
    return counts


def _merge(into: dict[str, int], more: dict[str, int]) -> None:
    for table, n in more.items():
        into[table] = into.get(table, 0) + n


def erase_conversation(view: WriteView, tenant_id: str, conversation_id: str) -> dict[str, int]:
    """The ``on_erase`` hook: a conversation's generated files go with it. A file is the
    conversation's content — the agent produced it *in* that conversation — so an erase that left
    it downloadable would leave part of the transcript behind. The bytes are tombstoned for the
    sweep; the rows go now, inside core's erase transaction."""
    counts: dict[str, int] = {}
    _advance(view, tenant_id, "conversation:" + conversation_id)
    for key, _ in view.prefix(BY_CONV, tenant_id, conversation_id):
        _merge(counts, _delete_file_in(view, tenant_id, key[2]))
    return counts


def erase_tenant(view: WriteView, tenant_id: str) -> dict[str, int]:
    """The ``on_tenant_erase`` hook: every file of one tenant, rows now, bytes by tombstone. The
    built-in table storage's rows are keyed by tenant and are swept here directly, so a tenant
    erase leaves no bytes behind even before the cleanup runs."""
    counts: dict[str, int] = {}
    _advance(view, tenant_id, "tenant")
    for key, _ in view.prefix(GENERATED, tenant_id):
        _merge(counts, _delete_file_in(view, tenant_id, key[1]))
    counts[BYTES.name] = view.delete_prefix(BYTES, tenant_id)
    return counts


def _advance(txn: WriteView, tenant_id: str, scope: str) -> None:
    row = txn.get(EPOCHS, (tenant_id, scope)) or {}
    txn.put(EPOCHS, (tenant_id, scope), {"value": row.get("value", 0) + 1})


def _epochs(txn: ReadView, tenant_id: str, conversation_id: str | None) -> list[int]:
    return [
        (txn.get(EPOCHS, (tenant_id, scope)) or {}).get("value", 0)
        for scope in ("tenant", "conversation:" + (conversation_id or ""))
    ]


class GeneratedFileStore:
    """The rows. Sync methods take the transaction (``_in``) so a caller composing several steps
    keeps one transaction; the async pair is the route's surface."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def source_epochs(self, tenant_id: str, conversation_id: str | None) -> list[int]:
        return await self.db.aread(lambda view: _epochs(view, tenant_id, conversation_id))

    async def begin_write(
        self,
        tenant_id: str,
        file_id: str,
        conversation_id: str | None,
        refs: list[FileRef],
        epochs: list[int] | None = None,
    ) -> None:
        def begin(txn):
            conversation = txn.get(CONVERSATIONS, (tenant_id, conversation_id)) if conversation_id else None
            if (conversation and conversation.get("status") == "deleted") or (
                epochs is not None and epochs != _epochs(txn, tenant_id, conversation_id)
            ):
                raise ValueError("Generated file source was erased")
            txn.put(
                INTENTS,
                (tenant_id, file_id),
                {
                    "epochs": _epochs(txn, tenant_id, conversation_id),
                    "refs": [_ref_to_row(ref) for ref in refs],
                },
            )

        await self.db.awrite(begin, FILES_MODULE.module_id, replicate=False)

    async def abandon_write(self, tenant_id: str, file_id: str) -> None:
        def abandon(txn):
            row = txn.get(INTENTS, (tenant_id, file_id))
            if row:
                for ref in row["refs"]:
                    _tombstone(txn, _ref_from_row(ref))
                txn.delete(INTENTS, (tenant_id, file_id))

        await self.db.awrite(abandon, FILES_MODULE.module_id, replicate=False)

    async def pending_writes(self):
        return await self.db.aread(lambda view: list(view.range(INTENTS)))

    # --- writing ------------------------------------------------------------------------------

    @staticmethod
    def insert_in(
        txn: WriteView,
        *,
        tenant_id: str,
        file_id: str,
        owner_user_id: str | None,
        conversation_id: str | None,
        filename: str,
        mime_type: str,
        ref: FileRef,
        pages: list[FileRef],
        parent_id: str | None,
        version: int,
        metadata: dict[str, Any] | None,
        created_at: datetime | None = None,
    ) -> GeneratedFile:
        if txn.get(GENERATED, (tenant_id, file_id)) is not None:
            raise ValueError("Generated file ID already exists")
        intent = txn.get(INTENTS, (tenant_id, file_id))
        conversation = txn.get(CONVERSATIONS, (tenant_id, conversation_id)) if conversation_id else None
        if (conversation and conversation.get("status") == "deleted") or (
            intent and intent["epochs"] != _epochs(txn, tenant_id, conversation_id)
        ):
            raise ValueError("Generated file source was erased")
        now = created_at or now_utc()
        if now.utcoffset() is None:
            raise ValueError("Generated file creation time must include a timezone")
        row = {
            "owner_user_id": owner_user_id,
            "conversation_id": conversation_id,
            "filename": filename,
            "mime_type": mime_type,
            "size": ref.size,
            "page_count": len(pages),
            "parent_id": parent_id,
            "version": version,
            "metadata": dict(metadata or {}),
            "created_at": now,
            "ref": _ref_to_row(ref),
        }
        txn.put(GENERATED, (tenant_id, file_id), row)
        created_us = to_us(now)
        txn.put(BY_OWNER, (tenant_id, owner_user_id or "", created_us, file_id), {})
        txn.put(BY_CREATED, (created_us, tenant_id, file_id), {})
        if conversation_id is not None:
            txn.put(BY_CONV, (tenant_id, conversation_id, file_id), {})
        for number, page in enumerate(pages, start=1):
            txn.put(PAGES, (tenant_id, file_id, number), {"ref": _ref_to_row(page)})
        if intent:
            txn.delete(INTENTS, (tenant_id, file_id))
        return _to_file(tenant_id, file_id, row)

    async def ainsert(self, **kwargs: Any) -> GeneratedFile:
        tenant_id = kwargs["tenant_id"]
        conversation_id = kwargs.get("conversation_id")
        return await self.db.awrite(
            lambda txn: self.insert_in(txn, **kwargs),
            FILES_MODULE.module_id,
            replicate=Context(tenant_id, conversation_id),
        )

    # --- reading ------------------------------------------------------------------------------

    @staticmethod
    def get_in(view: ReadView, tenant_id: str, file_id: str) -> GeneratedFile | None:
        row = view.get(GENERATED, (tenant_id, file_id))
        return _to_file(tenant_id, file_id, row) if row is not None else None

    async def aget(self, tenant_id: str, file_id: str) -> GeneratedFile | None:
        return await self.db.aread(lambda view: self.get_in(view, tenant_id, file_id))

    @staticmethod
    def page_ref_in(view: ReadView, tenant_id: str, file_id: str, page: int) -> FileRef | None:
        row = view.get(PAGES, (tenant_id, file_id, page))
        return _ref_from_row(row["ref"]) if row is not None else None

    async def apage_ref(self, tenant_id: str, file_id: str, page: int) -> FileRef | None:
        return await self.db.aread(lambda view: self.page_ref_in(view, tenant_id, file_id, page))

    async def alist_for_conversation(self, tenant_id: str, conversation_id: str) -> list[GeneratedFile]:
        """Every file a conversation produced, oldest first. Ownership is the caller's to check —
        the route filters by the principal, so a non-owner gets an empty list."""

        def _in(view: ReadView) -> list[GeneratedFile]:
            out = []
            for key, _ in view.prefix(BY_CONV, tenant_id, conversation_id):
                file = self.get_in(view, tenant_id, key[2])
                if file is not None:
                    out.append(file)
            out.sort(key=lambda f: (f.created_at, f.file_id))
            return out

        return await self.db.aread(_in)

    async def alist_for_owner(self, tenant_id: str, owner_user_id: str, *, limit: int = 100) -> list[GeneratedFile]:
        """The owner's files, newest first."""

        def _in(view: ReadView) -> list[GeneratedFile]:
            out = []
            for key, _ in view.prefix(BY_OWNER, tenant_id, owner_user_id, reverse=True, limit=limit):
                file = self.get_in(view, tenant_id, key[3])
                if file is not None:
                    out.append(file)
            return out

        return await self.db.aread(_in)

    # --- deleting -----------------------------------------------------------------------------

    def delete_expired(self, cutoff: datetime) -> int:
        """Drop every file created before ``cutoff`` (rows now, bytes by tombstone); how many."""
        with self.db.write_sync(FILES_MODULE.module_id, replicate=False) as txn:
            hi = pack_key(to_us(cutoff))
            victims = [(key[1], key[2]) for key, _ in txn.range(BY_CREATED, hi=hi)]
            for tenant_id, file_id in victims:
                _delete_file_in(txn, tenant_id, file_id)
            return len(victims)

    def delete_file(self, tenant_id: str, file_id: str) -> bool:
        with self.db.write_sync(FILES_MODULE.module_id, replicate=Context(tenant_id)) as txn:
            return bool(_delete_file_in(txn, tenant_id, file_id))

    def take_tombstones(self, *, limit: int = 500) -> list[FileRef]:
        """Read (without clearing) up to ``limit`` refs whose bytes still await deletion."""
        with self.db.read() as view:
            return [_ref_from_row(row["ref"]) for _, row in view.range(TOMBSTONES, limit=limit)]

    def clear_tombstone(self, ref: FileRef) -> None:
        with self.db.write_sync(FILES_MODULE.module_id, replicate=False) as txn:
            txn.delete(TOMBSTONES, (ref.tenant_id, ref.owner_id, ref.key))


__all__ = [
    "BYTES",
    "BY_CONV",
    "BY_CREATED",
    "BY_OWNER",
    "EXTENSION_ID",
    "FILES_MODULE",
    "GENERATED",
    "PAGES",
    "SCHEMA",
    "TOMBSTONES",
    "GeneratedFile",
    "GeneratedFileStore",
    "erase_conversation",
    "erase_tenant",
]
