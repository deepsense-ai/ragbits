"""Blob store: multimodal bytes live OUT of the conversation log, referenced by a ``blob://`` URI.

The append-only message log stores only a small content-addressed reference; the bytes live here —
the ``core/blobs`` table, dedup by sha256 per tenant. :class:`RecordBlobStore` is the one
implementation over the record backend — redb, SQLite or PostgreSQL alike, which is why it no
longer carries a backend's name (it was ``RedbBlobStore``; that spelling still imports and warns).
``BlobStore`` is the seam a bucket-backed store would enter through, and none is built (ADR 0011).
The reference is OURS — the model never sees it; we hydrate it to real bytes right before a call
and dehydrate new bytes back to a reference before appending to the log.

**Bytes move in chunks where they can.** :class:`StreamingBlobStore` is the optional half of the
seam — :meth:`RecordBlobStore.open_stream` and :meth:`RecordBlobStore.put_stream` — and
:func:`open_stream` / :func:`put_stream` are the callable form that falls back to the buffered
pair for a store that implements only it. A record backend hands its row over in one read (a row
*is* the unit of a record store), so what the chunked form buys there is that no caller above
holds a second copy of a 32 MiB attachment and an oversized upload is refused at the cap rather
than after the whole body has been accepted. A bucket-backed store entering through the same seam
streams for real, without a caller changing.
"""

from __future__ import annotations

import hashlib
import json
import re
import warnings
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any, Protocol

from rb2.db import Context, Database, WriteView

from .local_first import reader_for
from .tables import BLOB_REFS, BLOBS, CONVERSATION_BLOBS, CORE, now_utc

BLOB_SCHEME = "blob://"

#: How much of a blob moves at a time when it is read or written in chunks. Small enough that a
#: refused upload is refused early, large enough that a 32 MiB attachment is not 32 thousand
#: round-trips through a transport.
CHUNK_BYTES = 1024 * 1024

#: The ``storage`` marker a row carries when its bytes are inline in the record itself. The
#: literal is ``"redb"`` for compatibility, not because the backend is redb: it is written into
#: every existing store, and ``backfill.py`` and the standalone migration tool's scanners
#: (``migration/ragbits_migration``, outside the wheel) read it to decide where a blob's bytes are.
#: Renaming the value would strand every row already written; the class that writes it is what got
#: the backend-neutral name.
STORAGE_INLINE = "redb"

#: Every way a blob reference can appear inside payload text: our own ``blob://`` scheme and the
#: download route's ``/blobs/<sha>`` URL form. Matches are normalised to ``blob://<sha>``.
_BLOB_REF_RE = re.compile(r"(?:blob://|/blobs/)([0-9a-f]{64})")


def make_ref(data: bytes) -> str:
    """Content-addressed reference: identical bytes -> identical ref (natural dedup)."""
    return f"{BLOB_SCHEME}{hashlib.sha256(data).hexdigest()}"


def is_blob_ref(uri: str) -> bool:
    return uri.startswith(BLOB_SCHEME)


def extract_blob_refs(payload: object) -> set[str]:
    """Every blob ref mentioned anywhere in a JSON-serialisable payload."""
    text = json.dumps(payload, default=str)
    return {f"{BLOB_SCHEME}{sha}" for sha in _BLOB_REF_RE.findall(text)}


#: A link row's ``origin``: the file arrived as a user upload, or the agent generated it during a
#: run. Provenance only — **authorization is the ``link`` flag and nothing else**, so a reader
#: never has to ask which origin may be served.
ORIGIN_UPLOAD = "upload"
ORIGIN_GENERATED = "generated"


def record_blob_refs(
    txn: WriteView,
    tenant_id: str,
    conversation_id: str,
    refs: set[str] | list[str],
    *,
    link: bool,
    origin: str | None = None,
    run_id: str | None = None,
) -> None:
    """THE single maintainer of ``core/conversation_blobs`` + its ``blob_refs`` reverse index.

    ``link=True`` entries grant download access (written only at the server's own
    blob-materialization points); ``link=False`` records a *mention* — a ref that merely appears
    in payload text — for erase-time GC only. A mention must never grant access, and the flags
    merge monotonically, so a mention never downgrades an existing link.

    ``origin`` / ``run_id`` record *where a linked file came from* — a generated artifact and the
    run that produced it (:data:`ORIGIN_GENERATED`), or a user's upload. They are written once,
    by the first writer that knows, and never overwritten: a later re-link of the same file (the
    idempotent re-attach a resumed run makes) must not re-attribute it to the run that re-attached
    it. Nothing authorizes on them — erasure and download both read ``link`` — so a row written
    before this field existed behaves exactly as it did.
    """
    for ref in refs:
        key = (tenant_id, conversation_id, ref)
        row = txn.get(CONVERSATION_BLOBS, key) or {"link": False, "mention": False, "created_at": now_utc()}
        row["link"] = row.get("link", False) or link
        row["mention"] = row.get("mention", False) or not link
        if link and origin is not None and not row.get("origin"):
            row["origin"] = origin
            if run_id is not None:
                row["run_id"] = run_id
        txn.put(CONVERSATION_BLOBS, key, row)
        txn.put(BLOB_REFS, (tenant_id, ref, conversation_id), {})


@dataclass(frozen=True)
class BlobRead:
    """A blob being read in chunks: what it is, how big it is, and the bytes, not yet joined.

    ``chunks`` is consumed once. It is deliberately not a ``bytes`` field with a helper: a caller
    that wants the whole thing calls :meth:`read` and says so, and a caller that is copying the
    blob into a response never materialises it.
    """

    ref: str
    media_type: str
    byte_size: int
    chunks: Iterator[bytes]

    def read(self) -> bytes:
        """The whole blob, for a caller that genuinely needs it in one piece."""
        return b"".join(self.chunks)


class BlobStore(Protocol):
    """The store seam: one implementation today, :class:`RecordBlobStore` over the record backend.

    The sync pair is the primary contract (runners and the persist path call it from worker
    threads); ``aput``/``aget`` are the async surface for event-loop callers (serve endpoints).
    """

    def put(self, data: bytes, media_type: str, *, tenant_id: str) -> str: ...

    def get(self, ref: str, *, tenant_id: str) -> tuple[bytes, str]: ...

    async def aput(self, data: bytes, media_type: str, *, tenant_id: str) -> str: ...

    async def aget(self, ref: str, *, tenant_id: str) -> tuple[bytes, str]: ...


class StreamingBlobStore(BlobStore, Protocol):
    """The optional half of the seam: the same store, in chunks.

    Separate from :class:`BlobStore` rather than added to it so that an existing implementation
    (an application's own store, a test double) stays a valid ``BlobStore`` without growing two
    methods. :func:`open_stream` and :func:`put_stream` are what callers use; they fall back to
    the buffered pair when a store implements only that.
    """

    def open_stream(self, ref: str, *, tenant_id: str, chunk_bytes: int = CHUNK_BYTES) -> BlobRead: ...

    def put_stream(
        self, chunks: Iterable[bytes], media_type: str, *, tenant_id: str, max_bytes: int | None = None
    ) -> str: ...


def open_stream(store: BlobStore, ref: str, *, tenant_id: str, chunk_bytes: int = CHUNK_BYTES) -> BlobRead:
    """Read a blob in chunks through whichever half of the seam the store implements."""
    streaming = getattr(store, "open_stream", None)
    if streaming is not None:
        return streaming(ref, tenant_id=tenant_id, chunk_bytes=chunk_bytes)
    data, media_type = store.get(ref, tenant_id=tenant_id)
    return BlobRead(ref=ref, media_type=media_type, byte_size=len(data), chunks=chunked(data, chunk_bytes))


def put_stream(
    store: BlobStore, chunks: Iterable[bytes], media_type: str, *, tenant_id: str, max_bytes: int | None = None
) -> str:
    """Write a blob from chunks through whichever half of the seam the store implements.

    ``max_bytes`` is refused **while the chunks are being consumed**, so a store that cannot
    stream still does not accept an oversized upload in full before rejecting it.
    """
    streaming = getattr(store, "put_stream", None)
    if streaming is not None:
        return streaming(chunks, media_type, tenant_id=tenant_id, max_bytes=max_bytes)
    return store.put(join_chunks(chunks, max_bytes=max_bytes), media_type, tenant_id=tenant_id)


class BlobTooLarge(ValueError):
    """More bytes arrived than the caller allowed. Raised the moment the cap is passed, not after.

    A store-level error on purpose: the host maps it to its own typed refusal
    (``rb2.host.errors.PayloadTooLarge``), and ``rb2.history`` knows nothing of that layer.
    """


def chunked(data: bytes, chunk_bytes: int = CHUNK_BYTES) -> Iterator[bytes]:
    """``data``, in ``chunk_bytes`` slices — one materialised blob handed out a piece at a time."""
    size = max(1, chunk_bytes)
    for start in range(0, len(data), size):
        yield data[start : start + size]


def join_chunks(chunks: Iterable[bytes], *, max_bytes: int | None = None) -> bytes:
    """Consume ``chunks`` into one ``bytes``, refusing past ``max_bytes`` as it goes."""
    pieces: list[bytes] = []
    total = 0
    for chunk in chunks:
        piece = bytes(chunk)
        total += len(piece)
        if max_bytes is not None and total > max_bytes:
            raise BlobTooLarge(f"blob exceeds the {max_bytes} byte limit")
        pieces.append(piece)
    return b"".join(pieces)


class RecordBlobStore:
    """Content-addressed blob store backed by the ``core/blobs`` table of the record backend.

    One class for every record backend — redb, SQLite, PostgreSQL — because the table, the key
    and the dedup rule are the same on all three; the backend is the ``Database`` it is given.
    It was called ``RedbBlobStore`` when redb was the only one, and that name still imports (with
    a :class:`DeprecationWarning`) so a caller mid-migration is not broken by the rename.

    Insert-only with get-before-put — identical bytes are stored once *per tenant*. Dedup
    deliberately does not cross tenants: ``get()`` is keyed by tenant, and deleting a tenant's
    data must never strand (or expose) another tenant's blob.
    """

    def __init__(self, db: Database) -> None:
        self.db = db

    @staticmethod
    def _put_in(txn, data: bytes, media_type: str, tenant_id: str) -> str:
        ref = make_ref(data)
        if txn.get(BLOBS, (tenant_id, ref)) is None:
            txn.put(
                BLOBS,
                (tenant_id, ref),
                {
                    "media_type": media_type,
                    "byte_size": len(data),
                    "storage": STORAGE_INLINE,
                    "uri": None,
                    "data": data,
                    "created_at": now_utc(),
                },
            )
        return ref

    @staticmethod
    def _get_in(view, ref: str, tenant_id: str) -> tuple[bytes, str]:
        row = view.get(BLOBS, (tenant_id, ref))
        if row is None or row.get("data") is None:
            raise KeyError(f"blob not found (or stored off-database): {ref}")
        return bytes(row["data"]), row["media_type"]

    def put(self, data: bytes, media_type: str, *, tenant_id: str) -> str:
        """Store the bytes (content-addressed, per tenant); return the ``blob://`` ref.

        On dedup (identical bytes already stored) the FIRST writer's ``media_type`` is kept — a
        later upload of the same bytes under a different declared type serves the original type.
        Accepted PoC behavior: cosmetic at worst (an image may download as a chip), tenant-internal.
        """
        with self.db.write_sync(CORE.module_id, replicate=Context(tenant_id)) as txn:
            return self._put_in(txn, data, media_type, tenant_id)

    def get(self, ref: str, *, tenant_id: str) -> tuple[bytes, str]:
        with self.db.read() as view:
            return self._get_in(view, ref, tenant_id)

    async def aput(self, data: bytes, media_type: str, *, tenant_id: str) -> str:
        return await self.db.awrite(
            lambda txn: self._put_in(txn, data, media_type, tenant_id), CORE.module_id, replicate=Context(tenant_id)
        )

    async def aget(self, ref: str, *, tenant_id: str) -> tuple[bytes, str]:
        """Local-first: the local row's bytes, else the aggregate's blob store (ADR 0031) —
        an attachment of a conversation that arrived here through a cohort move or a handover
        has its bytes there, uploaded ahead of the turn that referenced it."""
        try:
            return await self.db.aread(lambda view: self._get_in(view, ref, tenant_id))
        except KeyError:
            reader = reader_for(self.db)
            if reader is None:
                raise
            digest = ref[len(BLOB_SCHEME) :] if ref.startswith(BLOB_SCHEME) else ref
            found = await reader.tolerant(reader.get_blob(tenant_id, digest), None)
            if found is None:
                raise
            return found

    # --- chunked access ---------------------------------------------------------------------

    def stat(self, ref: str, *, tenant_id: str) -> tuple[str, int]:
        """A blob's declared media type and size, without handing out its bytes."""
        with self.db.read() as view:
            row = view.get(BLOBS, (tenant_id, ref))
            if row is None:
                raise KeyError(f"blob not found: {ref}")
            data = row.get("data")
            size = row.get("byte_size") if data is None else len(data)
            return row["media_type"], int(size or 0)

    def open_stream(self, ref: str, *, tenant_id: str, chunk_bytes: int = CHUNK_BYTES) -> BlobRead:
        """This blob, as chunks.

        The row is read once, inside the view, and the view is closed before a single chunk is
        yielded: a record store's unit is the row, and a generator that held a ``ReadView`` open
        while its consumer wrote a socket would hold a read transaction across an await — exactly
        what ADR 0014 forbids. So what the chunking buys here is the caller's side of the copy,
        not the store's; a bucket-backed store implementing this same method streams for real.
        """
        data, media_type = self.get(ref, tenant_id=tenant_id)
        return BlobRead(ref=ref, media_type=media_type, byte_size=len(data), chunks=chunked(data, chunk_bytes))

    def put_stream(
        self, chunks: Iterable[bytes], media_type: str, *, tenant_id: str, max_bytes: int | None = None
    ) -> str:
        """Store a blob arriving in chunks, refusing past ``max_bytes`` **as they arrive**.

        The write itself still takes the assembled bytes — a row is written whole — but the cap
        is decided during the read, so an oversized upload costs the host the cap and not the
        sender's whole body.
        """
        return self.put(join_chunks(chunks, max_bytes=max_bytes), media_type, tenant_id=tenant_id)


#: The spelling this store had while redb was the only record backend. Kept importable for the
#: transition (ADR 0127, T11): a plain alias rather than a subclass, so ``isinstance`` and
#: ``is RecordBlobStore`` both still answer what a caller expects. ``from rb2.history.blobs
#: import RedbBlobStore`` warns through the module ``__getattr__`` below.
_RENAMED = {"RedbBlobStore": RecordBlobStore}


def __getattr__(name: str) -> Any:
    """Serve the retired spellings once, loudly, instead of silently forever."""
    replacement = _RENAMED.get(name)
    if replacement is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    warnings.warn(
        f"{name} is the pre-migration name of {replacement.__name__}; import {replacement.__name__} instead "
        "(the store is backed by the record backend, which is no longer necessarily redb).",
        DeprecationWarning,
        stacklevel=2,
    )
    return replacement


class GCSBlobStore:
    """Deprecated compatibility placeholder; this class has never stored or retrieved bytes.

    It remains importable for existing integrations, but is not a supported backend or a promise
    about future bucket storage. Use the supported record-backed store or supply a BlobStore
    implementation. Aggregate blob tiering has its own launcher-side seam.
    """

    def __init__(self, bucket: str, db: Database | None = None) -> None:
        warnings.warn(
            "GCSBlobStore is an unimplemented, deprecated placeholder; use a supported BlobStore implementation.",
            DeprecationWarning,
            stacklevel=2,
        )
        self.bucket = bucket
        self.db = db

    def put(self, data: bytes, media_type: str, *, tenant_id: str) -> str:  # pragma: no cover - stub
        raise NotImplementedError("GCSBlobStore is not implemented; use a supported BlobStore implementation.")

    def get(self, ref: str, *, tenant_id: str) -> tuple[bytes, str]:  # pragma: no cover - stub
        raise NotImplementedError

    async def aput(self, data: bytes, media_type: str, *, tenant_id: str) -> str:  # pragma: no cover - stub
        raise NotImplementedError

    async def aget(self, ref: str, *, tenant_id: str) -> tuple[bytes, str]:  # pragma: no cover - stub
        raise NotImplementedError
