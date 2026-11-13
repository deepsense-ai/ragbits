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

Files are addressed by ``(tenant_id, owner_id, key)``: an owner is whoever the feature says it is — a user id
for a personal skill, a conversation id for a generated file. The protocol is deliberately small (put, get,
delete,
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
import base64
import builtins
import json
import os
import re
import stat
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable
from urllib.parse import quote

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
    """Owner-scoped bytes under a key. Every method is async — a backend may be a bucket.

    External backends used for generated files also implement
    ``async settle_writes(refs: list[FileRef]) -> bool``: True acknowledges that no earlier
    write to these addresses can still complete. Recovery retains interrupted write intents
    until this acknowledgement. Merely checking whether bytes exist is not settlement.
    """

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
    """Named files below ``v2/<encoded tenant>/<encoded owner>``.

    Tenant and owner ids are base64-encoded into ``s-`` directory names, so no id — dot segments
    included — can name a path outside its scope. Keys are relative paths by construction
    (:func:`validate_key`). All traversal uses directory descriptors and O_NOFOLLOW, including
    sidecars, so a symlink in the tree is refused rather than followed. Writes land through a
    temporary file and a rename, so a reader never sees half a file. The filesystem work runs in a
    worker thread — the protocol is async and the event loop must not block on a disk. Legacy trees
    are never read implicitly; migrate explicitly with ``migrate_legacy``.
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).absolute()

    def _ensure_layout(self, *, create: bool = False) -> None:
        """Do not interpret a legacy tenant named v2 as a new-format storage tree."""
        try:
            with self._directory(self.root, create=create) as fd:
                try:
                    marker = self._read(fd, ".ragbits-layout")
                except FileNotFoundError:
                    if "v2" in os.listdir(fd):
                        raise FileStorageError("legacy v2 directory requires operator isolation before migration")
                    if not create:
                        return
                    try:
                        handle = os.open(
                            ".ragbits-layout", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd
                        )
                    except FileExistsError:
                        marker = self._read(fd, ".ragbits-layout")
                    else:
                        with os.fdopen(handle, "wb") as stream:
                            stream.write(b"ragbits-files-v2")
                            stream.flush()
                            os.fsync(stream.fileno())
                        marker = b"ragbits-files-v2"
                if marker != b"ragbits-files-v2":
                    raise FileStorageError("unrecognized file storage layout")
        except FileNotFoundError:
            if create:
                raise

    def _owner_dir(self, tenant_id: str, owner_id: str) -> Path:
        _validate_scope(tenant_id, owner_id)
        return self.root / "v2" / encode_scope_dir(tenant_id) / encode_scope_dir(owner_id)

    @contextmanager
    def _directory(self, path: Path, *, create: bool = False):
        fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
        try:
            for part in path.parts[1:]:
                if create:
                    try:
                        os.mkdir(part, dir_fd=fd)
                    except FileExistsError:
                        pass
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
            yield fd
        finally:
            os.close(fd)

    @staticmethod
    def _read(fd: int, name: str) -> bytes:
        handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(handle, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise FileStorageError("stored entry is not a regular file")
            return stream.read()

    def _put_sync(self, tenant_id: str, owner_id: str, key: str, data: bytes, content_type: str) -> FileRef:
        self._ensure_layout(create=True)
        validate_key(key)
        target = self._owner_dir(tenant_id, owner_id) / key
        with self._directory(target.parent, create=True) as fd:
            described = json.dumps({"content_type": content_type, "size": len(data)}).encode()
            for name, payload in ((target.name, data), (target.name + _META_SUFFIX, described)):
                tmp = ".tmp-" + uuid.uuid4().hex
                try:
                    handle = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
                    with os.fdopen(handle, "wb") as stream:
                        stream.write(payload)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
                finally:
                    try:
                        os.unlink(tmp, dir_fd=fd)
                    except FileNotFoundError:
                        pass
        return FileRef(tenant_id, owner_id, key, content_type, len(data))

    async def put(self, tenant_id: str, owner_id: str, key: str, data: bytes, *, content_type: str) -> FileRef:
        _validate_data(data, content_type)
        return await asyncio.to_thread(self._put_sync, tenant_id, owner_id, key, bytes(data), content_type)

    def _get_sync(self, ref: FileRef) -> bytes | None:
        self._ensure_layout()
        validate_key(ref.key)
        target = self._owner_dir(ref.tenant_id, ref.owner_id) / ref.key
        try:
            with self._directory(target.parent) as fd:
                self._read(fd, target.name + _META_SUFFIX)
                return self._read(fd, target.name)
        except FileNotFoundError:
            return None

    async def get(self, ref: FileRef) -> bytes | None:
        return await asyncio.to_thread(self._get_sync, ref)

    def _delete_sync(self, ref: FileRef) -> None:
        self._ensure_layout()
        validate_key(ref.key)
        target = self._owner_dir(ref.tenant_id, ref.owner_id) / ref.key
        try:
            with self._directory(target.parent) as fd:
                for name in (target.name + _META_SUFFIX, target.name):
                    try:
                        os.unlink(name, dir_fd=fd)
                    except FileNotFoundError:
                        pass
        except FileNotFoundError:
            return
        parent = target.parent
        owner = self._owner_dir(ref.tenant_id, ref.owner_id)
        while parent != owner:
            try:
                with self._directory(parent.parent) as fd:
                    os.rmdir(parent.name, dir_fd=fd)
            except OSError:
                break
            parent = parent.parent

    async def delete(self, ref: FileRef) -> None:
        await asyncio.to_thread(self._delete_sync, ref)

    def _entries(self, fd: int, prefix: str = "", *, strict: bool = False):
        for name in sorted(os.listdir(fd)):
            mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
            if stat.S_ISDIR(mode):
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    yield from self._entries(child, prefix + name + "/", strict=strict)
                finally:
                    os.close(child)
            elif name.endswith(_META_SUFFIX) and stat.S_ISREG(mode):
                key = prefix + name[: -len(_META_SUFFIX)]
                validate_key(key)
                described = json.loads(self._read(fd, name))
                data = self._read(fd, name[: -len(_META_SUFFIX)])
                yield key, described, data
            elif strict and not name.endswith(_META_SUFFIX) and name + _META_SUFFIX not in os.listdir(fd):
                raise FileStorageError("unrecognized legacy entry requires operator review")
            elif stat.S_ISLNK(mode):
                raise FileStorageError("symbolic link in stored files")

    def _list_sync(self, tenant_id: str, owner_id: str, prefix: str) -> builtins.list[FileRef]:
        self._ensure_layout()
        try:
            with self._directory(self._owner_dir(tenant_id, owner_id)) as fd:
                return [
                    FileRef(tenant_id, owner_id, key, row["content_type"], len(data))
                    for key, row, data in self._entries(fd)
                    if key.startswith(prefix)
                ]
        except FileNotFoundError:
            return []

    async def list(self, tenant_id: str, owner_id: str, prefix: str = "") -> builtins.list[FileRef]:
        return await asyncio.to_thread(self._list_sync, tenant_id, owner_id, prefix)

    async def migrate_legacy(self, tenant_id: str, owner_id: str) -> int:
        """Explicitly copy one reviewed legacy scope, retaining every original byte.

        Refuses ambiguous scope names, links and destination collisions. Suspicious scopes
        remain isolated in the legacy tree for operator review. Stop legacy writers first.
        """
        _validate_scope(tenant_id, owner_id)
        if tenant_id in {".", "..", "v2"} or owner_id in {".", ".."}:
            raise FileStorageError("ambiguous legacy scope requires operator review")

        def migrate() -> int:
            legacy = self.root / quote(tenant_id, safe="") / quote(owner_id, safe="")
            with self._directory(legacy) as fd:
                entries = list(self._entries(fd, strict=True))
            for key, row, data in entries:
                ref = FileRef(tenant_id, owner_id, key, row["content_type"], len(data))
                current = self._get_sync(ref)
                if current is not None and current != data:
                    raise FileStorageError("migration destination contains different bytes")
            for key, row, data in entries:
                self._put_sync(tenant_id, owner_id, key, data, row["content_type"])
            return len(entries)

        return await asyncio.to_thread(migrate)


def encode_scope_dir(name: str) -> str:
    return "s-" + base64.urlsafe_b64encode(name.encode()).decode().rstrip("=")


def decode_scope_dir(name: str) -> str:
    """Decode a v2 scope directory; legacy names require explicit migration."""
    if not name.startswith("s-"):
        raise FileStorageError("not a v2 scope directory")
    encoded = name[2:]
    return base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode()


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
