"""The file-storage seam: owner-scoped bytes under a key, behind one protocol (ADR 0117).

The database (:class:`rb2.db.Database`) holds *structured* rows: a skill's manifest, a report's
metadata, who owns what. The bytes those rows point at — a bundle's reference files, a generated
spreadsheet — are a different kind of thing: opaque, sometimes large, and the one part of a
feature's data an operator may want on a disk or a bucket rather than inside the record file.
:class:`FileStorage` is that split. A feature keeps its rows in the database and its bytes behind
this protocol, and the two backends here answer both deployment shapes without the feature
knowing which one it got:

- :class:`DatabaseFileStorage` — the ``core/files`` table of the server's own database. The
  default: one file to back up, one transaction discipline, nothing to mount.
- :class:`LocalDirectoryFileStorage` — a directory tree, one file per key plus a sidecar for its
  media type. For a deployment with a volume to put bytes on, and for reading what was stored
  with ordinary tools.

Files are addressed by ``(tenant_id, owner_id, key)``: an owner is whoever the feature says it is — a user id for a personal skill, a
conversation id for a generated file. The protocol is deliberately small (put, get, delete,
list) and has no notion of access: *who may read a file* is the feature's decision, taken on its
own rows before it asks for bytes, exactly as blob downloads are authorized through conversation
links and never through the blob store (ADR 0011).

Not the blob store. ``rb2.history.blobs`` is content-addressed (``blob://<sha256>``) and
conversation-entitled; a file here is *named* — the same bytes under two keys are two files, and
overwriting a key replaces them. The two coexist because they answer different questions: "is
this exact content already stored?" versus "what does this owner call this thing?".
"""

from __future__ import annotations

import asyncio
import builtins
import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable
from urllib.parse import quote, unquote

if TYPE_CHECKING:
    from rb2.db import Database

#: Ceiling on one file's bytes. Files ride the event loop as one ``bytes`` value and, in the
#: database backend, one row — this is the size past which neither is a reasonable shape.
MAX_FILE_BYTES = 32 * 1024 * 1024

#: What a key may look like: ``/``-separated segments of letters, digits, ``.``, ``_``, ``-``,
#: no empty, ``.`` or ``..`` segments, no leading or trailing slash. The rule exists for the
#: directory backend — a key is a relative path there — and is enforced by every backend, so the
#: same key is legal everywhere or nowhere.
_SEGMENT_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,254}\Z")
MAX_KEY_CHARS = 512

#: The directory backend's sidecar suffix. A key ending in it is refused so a sidecar can never
#: be mistaken for a file or a file for a sidecar.
_META_SUFFIX = ".ragbits-meta.json"


class FileStorageError(ValueError):
    """A request the storage refuses on its face — a malformed key, a file over the ceiling."""


@dataclass(frozen=True)
class FileRef:
    """One stored file's identity and the two facts every caller needs before fetching bytes."""

    tenant_id: str
    owner_id: str
    key: str
    content_type: str
    size: int


@runtime_checkable
class FileStorage(Protocol):
    """Owner-scoped bytes under a key. Every method is async — a backend may be a bucket."""

    async def put(self, tenant_id: str, owner_id: str, key: str, data: bytes, *, content_type: str) -> FileRef:
        """Store ``data`` under ``key`` for this owner, replacing whatever the key held."""
        ...

    async def get(self, ref: FileRef) -> bytes | None:
        """The bytes ``ref`` names, or ``None`` when nothing is stored there any more."""
        ...

    async def delete(self, ref: FileRef) -> None:
        """Remove the file. Deleting what is already gone is not an error."""
        ...

    async def list(self, tenant_id: str, owner_id: str, prefix: str = "") -> builtins.list[FileRef]:
        """Every file of this owner whose key starts with ``prefix``, in key order."""
        ...


def validate_key(key: str) -> str:
    """The key if it is well formed, else :class:`FileStorageError` saying what is wrong."""
    if not isinstance(key, str) or not key:
        raise FileStorageError("a file key must be a non-empty string")
    if len(key) > MAX_KEY_CHARS:
        raise FileStorageError(f"a file key is at most {MAX_KEY_CHARS} characters")
    if key.endswith(_META_SUFFIX):
        raise FileStorageError(f"a file key may not end in {_META_SUFFIX!r}")
    for segment in key.split("/"):
        if not _SEGMENT_RE.fullmatch(segment):
            raise FileStorageError(
                f"file key {key!r} is not usable: segments are letters, digits, `.`, `_` and `-`, "
                "start with a letter, digit or `_`, and are separated by single slashes"
            )
    return key


def _validate_scope(tenant_id: str, owner_id: str) -> None:
    for label, value in (("tenant_id", tenant_id), ("owner_id", owner_id)):
        if not isinstance(value, str) or not value:
            raise FileStorageError(f"{label} must be a non-empty string")


def _validate_data(data: bytes, content_type: str) -> None:
    if not isinstance(data, (bytes, bytearray)):
        raise FileStorageError("file data must be bytes")
    if len(data) > MAX_FILE_BYTES:
        raise FileStorageError(f"a file is at most {MAX_FILE_BYTES} bytes, got {len(data)}")
    if not isinstance(content_type, str) or not content_type.strip():
        raise FileStorageError("content_type must be a non-empty media type")


# --- the database backend --------------------------------------------------------------------


class DatabaseFileStorage:
    """:class:`FileStorage` over the ``core/files`` table of the server's database.

    One row per file, written in its own short transaction: the protocol is async and a backend
    is not allowed to assume it is called inside a caller's write, so nothing here shares a
    transaction (a method that opened its own write inside ``Database.awrite`` would deadlock on
    redb's single writer — see ``core/rb2-db``).
    """

    def __init__(self, db: Database) -> None:
        self.db = db

    async def put(self, tenant_id: str, owner_id: str, key: str, data: bytes, *, content_type: str) -> FileRef:
        from rb2.db import Context

        from rb2.history.tables import CORE, FILES, now_utc

        _validate_scope(tenant_id, owner_id)
        validate_key(key)
        _validate_data(data, content_type)
        payload = bytes(data)
        row = {"content_type": content_type, "size": len(payload), "data": payload, "created_at": now_utc()}
        await self.db.awrite(
            lambda txn: txn.put(FILES, (tenant_id, owner_id, key), row),
            CORE.module_id,
            replicate=Context(tenant_id),
        )
        return FileRef(tenant_id, owner_id, key, content_type, len(payload))

    async def get(self, ref: FileRef) -> bytes | None:
        from rb2.history.tables import FILES

        row = await self.db.aread(lambda view: view.get(FILES, (ref.tenant_id, ref.owner_id, ref.key)))
        if row is None or row.get("data") is None:
            return None
        return bytes(row["data"])

    async def delete(self, ref: FileRef) -> None:
        from rb2.db import Context

        from rb2.history.tables import CORE, FILES

        await self.db.awrite(
            lambda txn: txn.delete(FILES, (ref.tenant_id, ref.owner_id, ref.key)),
            CORE.module_id,
            replicate=Context(ref.tenant_id),
        )

    async def list(self, tenant_id: str, owner_id: str, prefix: str = "") -> builtins.list[FileRef]:
        from rb2.history.tables import FILES

        _validate_scope(tenant_id, owner_id)
        rows = await self.db.aread(lambda view: view.prefix(FILES, tenant_id, owner_id))
        return [
            FileRef(tenant_id, owner_id, key[2], row["content_type"], int(row["size"]))
            for key, row in rows
            if key[2].startswith(prefix)
        ]


# --- the directory backend --------------------------------------------------------------------


class LocalDirectoryFileStorage:
    """:class:`FileStorage` over a directory: ``<root>/<tenant>/<owner>/<key>`` holds the bytes and
    ``<key>.ragbits-meta.json`` beside it holds the media type and size.

    Tenant and owner ids are percent-encoded into directory names, but dot-segment ids are
    preserved and can escape their scope. This backend also assumes a trusted directory tree;
    symlinks can escape it. Keys are relative paths by construction (:func:`validate_key`).
    Writes land through a temporary file and a rename, so a reader never sees half a file. The
    filesystem work runs in a worker thread — the protocol is async and the event loop must not
    block on a disk.
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def _owner_dir(self, tenant_id: str, owner_id: str) -> Path:
        _validate_scope(tenant_id, owner_id)
        return self.root / quote(tenant_id, safe="") / quote(owner_id, safe="")

    def _paths(self, ref_tenant: str, ref_owner: str, key: str) -> tuple[Path, Path]:
        validate_key(key)
        target = self._owner_dir(ref_tenant, ref_owner) / key
        return target, target.with_name(target.name + _META_SUFFIX)

    def _put_sync(self, tenant_id: str, owner_id: str, key: str, data: bytes, content_type: str) -> FileRef:
        target, meta = self._paths(tenant_id, owner_id, key)
        target.parent.mkdir(parents=True, exist_ok=True)
        # Bytes first, then the sidecar: a listing treats a file without a sidecar as absent, so a
        # crash between the two leaves nothing half-described.
        described = json.dumps({"content_type": content_type, "size": len(data)}).encode()
        for path, payload in ((target, data), (meta, described)):
            fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(payload)
                os.replace(tmp, path)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
        return FileRef(tenant_id, owner_id, key, content_type, len(data))

    async def put(self, tenant_id: str, owner_id: str, key: str, data: bytes, *, content_type: str) -> FileRef:
        _validate_data(data, content_type)
        return await asyncio.to_thread(self._put_sync, tenant_id, owner_id, key, bytes(data), content_type)

    def _get_sync(self, ref: FileRef) -> bytes | None:
        target, meta = self._paths(ref.tenant_id, ref.owner_id, ref.key)
        if not meta.is_file() or not target.is_file():
            return None
        return target.read_bytes()

    async def get(self, ref: FileRef) -> bytes | None:
        return await asyncio.to_thread(self._get_sync, ref)

    def _delete_sync(self, ref: FileRef) -> None:
        target, meta = self._paths(ref.tenant_id, ref.owner_id, ref.key)
        # Sidecar first: without it the file is already invisible to `list` and `get`.
        meta.unlink(missing_ok=True)
        target.unlink(missing_ok=True)
        # Empty directories the key's segments created are swept back up to the owner's, so a
        # deleted bundle does not leave its skeleton behind. Stops at the first non-empty one.
        owner_dir = self._owner_dir(ref.tenant_id, ref.owner_id)
        parent = target.parent
        while parent != owner_dir and parent.is_relative_to(owner_dir):
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent

    async def delete(self, ref: FileRef) -> None:
        await asyncio.to_thread(self._delete_sync, ref)

    def _list_sync(self, tenant_id: str, owner_id: str, prefix: str) -> builtins.list[FileRef]:
        owner_dir = self._owner_dir(tenant_id, owner_id)
        if not owner_dir.is_dir():
            return []
        refs: list[FileRef] = []
        for meta in sorted(owner_dir.rglob(f"*{_META_SUFFIX}")):
            key = str(meta.relative_to(owner_dir)).replace(os.sep, "/")[: -len(_META_SUFFIX)]
            if not key.startswith(prefix) or not (owner_dir / key).is_file():
                continue
            try:
                described = json.loads(meta.read_text(encoding="utf-8"))
                refs.append(FileRef(tenant_id, owner_id, key, str(described["content_type"]), int(described["size"])))
            except (OSError, ValueError, KeyError, TypeError):
                # A sidecar this code did not write, or one torn mid-write: the file is not
                # described, so it is not listed — the same rule `get` applies.
                continue
        refs.sort(key=lambda ref: ref.key)
        return refs

    async def list(self, tenant_id: str, owner_id: str, prefix: str = "") -> builtins.list[FileRef]:
        return await asyncio.to_thread(self._list_sync, tenant_id, owner_id, prefix)


def decode_scope_dir(name: str) -> str:
    """The tenant or owner id a directory name of :class:`LocalDirectoryFileStorage` encodes —
    for an operator reading the tree, the inverse of the encoding ``put`` applied."""
    return unquote(name)


__all__ = [
    "MAX_FILE_BYTES",
    "MAX_KEY_CHARS",
    "DatabaseFileStorage",
    "FileRef",
    "FileStorage",
    "FileStorageError",
    "LocalDirectoryFileStorage",
    "decode_scope_dir",
    "validate_key",
]
