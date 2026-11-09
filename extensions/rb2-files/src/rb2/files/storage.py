"""The built-in :class:`rb2.core.files.FileStorage`: bytes in this extension's own ``files/bytes``
table, so the feature works out of the box on the one embedded database every server already has
(ADR 0014). An application with a bucket hands ``files(storage=...)`` its own implementation and
this one is never constructed.

Keyed ``(tenant_id, owner_id, key)`` — exactly the :class:`~rb2.core.files.FileRef`'s address —
so ``get`` is one lookup and ``list`` is one prefix scan. Not content-addressed: two owners storing
the same bytes store them twice, and overwriting a key replaces its bytes. Both are the seam's
contract, not a shortcoming; dedup is the blob store's property, for blobs.
"""

from __future__ import annotations

from rb2.db import Database, ReadView, WriteView
from rb2.ext.files import FileRef

from .store import BYTES, FILES_MODULE


class TableFileStorage:
    """Owner-scoped bytes in the ``files/bytes`` table (msgpack ``bin``, no base64 tax)."""

    def __init__(self, db: Database) -> None:
        self.db = db

    @staticmethod
    def put_in(txn: WriteView, tenant_id: str, owner_id: str, key: str, data: bytes, content_type: str) -> FileRef:
        """Store bytes inside a caller's transaction, for atomic file imports."""
        txn.put(BYTES, (tenant_id, owner_id, key), {"content_type": content_type, "size": len(data), "data": data})
        return FileRef(tenant_id=tenant_id, owner_id=owner_id, key=key, content_type=content_type, size=len(data))

    @staticmethod
    def _get_in(view: ReadView, ref: FileRef) -> bytes | None:
        row = view.get(BYTES, (ref.tenant_id, ref.owner_id, ref.key))
        return bytes(row["data"]) if row is not None and row.get("data") is not None else None

    async def put(self, tenant_id: str, owner_id: str, key: str, data: bytes, *, content_type: str) -> FileRef:
        return await self.db.awrite(
            lambda txn: self.put_in(txn, tenant_id, owner_id, key, bytes(data), content_type),
            FILES_MODULE.module_id,
            replicate=False,
        )

    async def get(self, ref: FileRef) -> bytes | None:
        return await self.db.aread(lambda view: self._get_in(view, ref))

    async def delete(self, ref: FileRef) -> None:
        await self.db.awrite(
            lambda txn: txn.delete(BYTES, (ref.tenant_id, ref.owner_id, ref.key)),
            FILES_MODULE.module_id,
            replicate=False,
        )

    async def list(self, tenant_id: str, owner_id: str, prefix: str = "") -> list[FileRef]:
        def _in(view: ReadView) -> list[FileRef]:
            return [
                FileRef(
                    tenant_id=tenant_id,
                    owner_id=owner_id,
                    key=key[2],
                    content_type=row["content_type"],
                    size=int(row["size"]),
                )
                for key, row in view.prefix(BYTES, tenant_id, owner_id)
                if key[2].startswith(prefix)
            ]

        return await self.db.aread(_in)


__all__ = ["TableFileStorage"]
