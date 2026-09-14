"""Blob store: multimodal bytes live OUT of the conversation log, referenced by a ``blob://`` URI.

The append-only message log stores only a small content-addressed reference; the bytes live here —
the ``core/blobs`` table, dedup by sha256 per tenant. ``RedbBlobStore`` is the one implementation;
``BlobStore`` is the seam a bucket-backed store would enter through, and none is built (ADR 0011).
The reference is OURS — the model never sees it; we hydrate it to real bytes right before a call
and dehydrate new bytes back to a reference before appending to the log.
"""

from __future__ import annotations

import hashlib
import json
import re
import warnings
from typing import Protocol

from rb2.db import Context, Database, WriteView

from .local_first import reader_for
from .tables import BLOB_REFS, BLOBS, CONVERSATION_BLOBS, CORE, now_utc

BLOB_SCHEME = "blob://"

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


def record_blob_refs(
    txn: WriteView, tenant_id: str, conversation_id: str, refs: set[str] | list[str], *, link: bool
) -> None:
    """THE single maintainer of ``core/conversation_blobs`` + its ``blob_refs`` reverse index.

    ``link=True`` entries grant download access (written only at the server's own
    blob-materialization points); ``link=False`` records a *mention* — a ref that merely appears
    in payload text — for erase-time GC only. A mention must never grant access, and the flags
    merge monotonically, so a mention never downgrades an existing link."""
    for ref in refs:
        key = (tenant_id, conversation_id, ref)
        row = txn.get(CONVERSATION_BLOBS, key) or {"link": False, "mention": False, "created_at": now_utc()}
        row["link"] = row.get("link", False) or link
        row["mention"] = row.get("mention", False) or not link
        txn.put(CONVERSATION_BLOBS, key, row)
        txn.put(BLOB_REFS, (tenant_id, ref, conversation_id), {})


class BlobStore(Protocol):
    """The store seam: one implementation today, ``RedbBlobStore`` over the embedded table.

    The sync pair is the primary contract (runners and the persist path call it from worker
    threads); ``aput``/``aget`` are the async surface for event-loop callers (serve endpoints).
    """

    def put(self, data: bytes, media_type: str, *, tenant_id: str) -> str: ...

    def get(self, ref: str, *, tenant_id: str) -> tuple[bytes, str]: ...

    async def aput(self, data: bytes, media_type: str, *, tenant_id: str) -> str: ...

    async def aget(self, ref: str, *, tenant_id: str) -> tuple[bytes, str]: ...


class RedbBlobStore:
    """Content-addressed blob store backed by the ``core/blobs`` table.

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
                    "storage": "redb",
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
