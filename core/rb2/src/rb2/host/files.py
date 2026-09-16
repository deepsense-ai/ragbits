"""The host's file service: where a conversation's bytes actually live, and the rules they obey.

ADR 0127 §3, T11. A runtime reaches an attachment only through the ``files.*`` operations of
:mod:`rb2.host.session`, which decide *whether this conversation may have these bytes*. This
module is the other half: *what a file is allowed to be, and how it moves*. The split is the
point —

* :class:`~rb2.host.session.ConversationSession` owns **authorization**: the capability, the
  server-written ``link=True`` row, the erasure race. It never learns where bytes are kept.
* :class:`HostFileService` owns **storage**: the :class:`~rb2.history.blobs.BlobStore` handle
  (and, for a bucket-backed store, whatever credential that handle closes over), the size cap,
  the media-type rule, and the chunking.

A runtime therefore never holds a store handle, a bucket name, a path, a DSN or a signed URL. It
holds a ``blob://<sha256>`` reference, which is meaningless without a link row it cannot write.

**Bytes move in chunks.** :meth:`HostFileService.open` answers a
:class:`~rb2.history.blobs.BlobRead` — media type, size, and an iterator — so nothing above
this module has to hold a whole attachment to copy it into a response, and
:meth:`HostFileService.store_file` consumes an upload as it arrives and refuses at the cap rather than
after the sender's whole body is in the host's memory. Over a record backend a blob's bytes still
leave the store in one row read (:meth:`~rb2.history.blobs.RecordBlobStore.open_stream` says
why); the seam is shaped so that a bucket-backed store streams for real without a caller above
changing a line.

**Not the named-file seam.** ``rb2.core.files.FileStorage`` (ADR 0117) stores *named*,
owner-scoped bytes for features — a skill bundle, a generated report — and stays a host-side
service: it is not reachable from a capability, because ADR 0127 §3 puts only the
content-addressed, conversation-entitled files on the runtime's surface. A feature that needs to
hand a runtime one of its files does it through that feature's own host service, which decides
its own authorization and may link the bytes into the conversation here.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from rb2.core.artifacts import UploadLimits
from rb2.history.blobs import (
    CHUNK_BYTES,
    BlobRead,
    BlobStore,
    BlobTooLarge,
    chunked,
    open_stream,
    put_stream,
)

from .errors import BadRequest, NotFound, PayloadTooLarge

#: The largest file this surface will store. Bytes refuse rather than clamp (there is no partial
#: upload that means anything), and the cap is the host's, not the runtime's: a runtime is told
#: ``payload_too_large`` and nothing about what the limit is or where the bytes would have gone.
MAX_FILE_BYTES = 32 * 1024 * 1024

#: The longest a declared media type may be. A media type is a short token; anything longer is a
#: payload wearing a header's name.
MAX_MEDIA_TYPE_CHARS = 255

#: What a declared media type must look like before it is stored: ``type/subtype``, optionally
#: with parameters. Checked rather than parsed — the value is echoed back on download, so it is
#: the one client-supplied string that reaches a browser, and the download routes already serve
#: every blob as ``nosniff`` attachment for exactly that reason.
_MEDIA_TYPE_SEPARATOR = "/"


@dataclass(frozen=True)
class StoredFile:
    """What the host stored, as the host knows it. The ``ref`` is the whole of what it hands back."""

    ref: str
    media_type: str
    byte_size: int


@dataclass(frozen=True)
class FilePolicy:
    """The content rules a file must pass before the host keeps it.

    The same judgement the request gate applies to a user's upload
    (:func:`rb2.core.artifacts.reject_attachments`), applied to a runtime's — because an agent
    that has been talked into writing a file is exactly as untrusted a source as a browser, and
    an artifact reaching the store through ``files.put`` would otherwise skip the rule an upload
    of the same bytes obeys. :meth:`from_upload_limits` is how a host states it once.
    """

    max_bytes: int = MAX_FILE_BYTES

    #: ``None`` accepts any well-formed type; a tuple refuses anything not listed. The comparison
    #: is on the bare ``type/subtype``, so ``text/plain; charset=utf-8`` matches ``text/plain``.
    allowed_media_types: tuple[str, ...] | None = None

    chunk_bytes: int = CHUNK_BYTES

    def __post_init__(self) -> None:
        if not isinstance(self.max_bytes, int) or isinstance(self.max_bytes, bool) or self.max_bytes < 1:
            raise ValueError(f"max_bytes must be a positive integer, got {self.max_bytes!r}")
        if isinstance(self.allowed_media_types, str):
            raise ValueError("allowed_media_types must be a sequence of types, not one string")
        if self.allowed_media_types is not None:
            object.__setattr__(
                self, "allowed_media_types", tuple(str(m).strip().lower() for m in self.allowed_media_types)
            )

    @classmethod
    def from_upload_limits(cls, limits: UploadLimits, *, chunk_bytes: int = CHUNK_BYTES) -> FilePolicy:
        """The policy that matches this deployment's upload caps.

        Per *file*, not per message: ``max_count`` and ``max_total_bytes`` bound one client
        request, which is not what a run's file writes are.
        """
        return cls(
            max_bytes=limits.max_bytes,
            allowed_media_types=limits.allowed_mime_types,
            chunk_bytes=chunk_bytes,
        )

    def media_type(self, declared: object) -> str:
        """The media type to store, or :class:`~rb2.host.errors.BadRequest`.

        Refusing here rather than substituting a default is deliberate: a file whose type the host
        had to invent is a file the next reader will serve under a type nobody declared.
        """
        if not isinstance(declared, str):
            raise BadRequest
        value = declared.strip()
        if not value or len(value) > MAX_MEDIA_TYPE_CHARS:
            raise BadRequest
        if _MEDIA_TYPE_SEPARATOR not in value or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
            raise BadRequest
        if self.allowed_media_types is not None:
            base = value.split(";", 1)[0].strip().lower()
            if base not in self.allowed_media_types:
                raise BadRequest
        return value


class HostFileService:
    """The host's side of every file a conversation owns: one store, one policy, no credentials out.

    Constructed once beside the database in the host's lifespan and handed to the
    :class:`~rb2.host.session.SessionAuthority`. Nothing here consults a capability or a link
    row — a caller that reaches this class has already been authorized, which is why every method
    takes a ``tenant_id`` and none takes a conversation: *entitlement* is the session's question,
    *tenancy* is the store's (content-addressed dedup never crosses a tenant, ADR 0011).
    """

    def __init__(self, store: BlobStore, *, policy: FilePolicy | None = None) -> None:
        self.store = store
        self.policy = policy or FilePolicy()

    def open(self, ref: str, *, tenant_id: str) -> BlobRead:
        """This file, as chunks, or :class:`~rb2.host.errors.NotFound`.

        ``NotFound`` covers "no such blob" and "the row is here but its bytes are not" (a blob
        whose bytes were tiered away or stripped) alike: to a caller they are the same answer, and
        distinguishing them would tell an unauthorized guess that its ref exists.
        """
        try:
            return open_stream(self.store, ref, tenant_id=tenant_id, chunk_bytes=self.policy.chunk_bytes)
        except (KeyError, FileNotFoundError) as exc:
            raise NotFound from exc

    def read(self, ref: str, *, tenant_id: str) -> BlobRead:
        """The whole file, materialised, for a caller that cannot take it in pieces.

        Returns a :class:`~rb2.history.blobs.BlobRead` whose ``chunks`` are already in memory,
        so the buffered and chunked paths answer the same type and a caller upgrading to
        :meth:`open` changes nothing but where it consumes.
        """
        opened = self.open(ref, tenant_id=tenant_id)
        data = opened.read()
        return BlobRead(
            ref=opened.ref,
            media_type=opened.media_type,
            byte_size=len(data),
            chunks=chunked(data, self.policy.chunk_bytes),
        )

    def store_file(self, chunks: Iterable[bytes] | bytes, declared_type: object, *, tenant_id: str) -> StoredFile:
        """Validate and store an arriving file; return what the host now holds.

        The cap is enforced **while the chunks are consumed**, so an oversized upload costs the
        host one cap's worth of memory and not the sender's whole body — which is the difference
        between a bound and a hope when the sender is a compromised runtime.
        """
        media_type = self.policy.media_type(declared_type)
        pieces = self._pieces(chunks)
        counted = _CountingChunks(pieces)
        try:
            ref = put_stream(self.store, counted, media_type, tenant_id=tenant_id, max_bytes=self.policy.max_bytes)
        except BlobTooLarge as exc:
            raise PayloadTooLarge from exc
        return StoredFile(ref=ref, media_type=media_type, byte_size=counted.total)

    @staticmethod
    def _pieces(chunks: Iterable[bytes] | bytes) -> Iterable[bytes]:
        if isinstance(chunks, (bytes, bytearray, memoryview)):
            return (bytes(chunks),)
        if isinstance(chunks, str) or not hasattr(chunks, "__iter__"):
            raise BadRequest
        return chunks


class _CountingChunks:
    """An iterable that remembers how many bytes went through it — the stored size, without a
    second pass over bytes the store has already taken."""

    def __init__(self, chunks: Iterable[bytes]) -> None:
        self._chunks = chunks
        self.total = 0

    def __iter__(self):
        for chunk in self._chunks:
            if not isinstance(chunk, (bytes, bytearray, memoryview)):
                raise BadRequest
            piece = bytes(chunk)
            self.total += len(piece)
            yield piece
