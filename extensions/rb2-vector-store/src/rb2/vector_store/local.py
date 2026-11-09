"""Exact vector search in ragbits's record database, intended for small corpora."""

from __future__ import annotations

import heapq
import math
import threading

from rb2.db import Context, Database, ModuleHandle, ReadView, Schema, WriteView, keys

from .model import (
    EXTENSION_ID,
    IndexInfo,
    IndexSpec,
    RecordPage,
    SearchHit,
    SearchQuery,
    VectorRecord,
    VectorStoreError,
)

MODULE = ModuleHandle(EXTENSION_ID)
INDEXES = MODULE.table("indexes", key=("tenant_id", "index_id"))
RECORDS = MODULE.table("records", key=("tenant_id", "index_id", "record_id"))
SCHEMA = Schema(version=1, tables=[INDEXES, RECORDS])


def erase_tenant(txn: WriteView, tenant: str) -> dict[str, int]:
    return {table.full: txn.delete_prefix(table, tenant) for table in (RECORDS, INDEXES)}


def _index(view: ReadView, tenant: str, index: str) -> IndexInfo:
    row = view.get(INDEXES, (tenant, index))
    if row is None:
        raise VectorStoreError("Index not found", 404)
    return IndexInfo.model_validate(row)


def _vector(spec: IndexInfo, vector: list[float]) -> None:
    if len(vector) != spec.dimensions:
        raise VectorStoreError(f"Expected {spec.dimensions} vector dimensions, got {len(vector)}")
    if spec.metric == "cosine" and not any(vector):
        raise VectorStoreError("Cosine vectors must have a nonzero norm")


def _json_equal(left, right) -> bool:
    # JSON booleans are distinct from numbers, unlike Python's True == 1.
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_json_equal(left[k], right[k]) for k in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_json_equal(a, b) for a, b in zip(left, right))
    return left == right


def _score(metric: str, left: list[float], right: list[float]) -> float:
    if metric == "cosine":
        a, b = math.hypot(*left), math.hypot(*right)
        return max(-1.0, min(1.0, math.fsum((x / a) * (y / b) for x, y in zip(left, right))))
    if metric == "dot":
        return math.fsum(x * y for x, y in zip(left, right))
    return -math.dist(left, right)


class LocalVectorStore:
    """Durable, tenant-isolated indexes on the host's database; no separate native library.

    Reads and short writes run through the database's async worker. Search is an exact scan,
    O(records × dimensions), not an approximate nearest-neighbour index. Use an external backend
    for large corpora. Schema application and database lifetime belong to the host.
    """

    def __init__(self, db: Database):
        self.db = db

    async def indexes(self, tenant: str) -> list[IndexInfo]:
        return await self.db.aread(
            lambda view: [IndexInfo.model_validate(row) for _, row in view.prefix(INDEXES, tenant)]
        )

    async def create_index(self, tenant: str, spec: IndexSpec) -> IndexInfo:
        spec = IndexSpec.model_validate(spec.model_dump())

        def write(txn):
            if txn.get(INDEXES, (tenant, spec.id)) is not None:
                raise VectorStoreError("Index already exists", 409)
            info = IndexInfo(**spec.model_dump(), count=0)
            txn.put(INDEXES, (tenant, spec.id), info.model_dump())
            return info

        return await self.db.awrite(write, MODULE.module_id, replicate=Context(tenant))

    async def delete_index(self, tenant: str, index: str) -> None:
        def write(txn):
            _index(txn, tenant, index)
            txn.delete_prefix(RECORDS, tenant, index)
            txn.delete(INDEXES, (tenant, index))

        await self.db.awrite(write, MODULE.module_id, replicate=Context(tenant))

    async def upsert(self, tenant: str, index: str, records: list[VectorRecord]) -> None:
        if not 1 <= len(records) <= 100:
            raise VectorStoreError("Supply between 1 and 100 records")
        records = [VectorRecord.model_validate(record.model_dump()) for record in records]
        if len({record.id for record in records}) != len(records):
            raise VectorStoreError("Duplicate record ids in batch")

        def write(txn):
            info = _index(txn, tenant, index)
            for record in records:
                _vector(info, record.vector)
            for record in records:
                key = (tenant, index, record.id)
                if txn.get(RECORDS, key) is None:
                    info.count += 1
                txn.put(RECORDS, key, record.model_dump())
            txn.put(INDEXES, (tenant, index), info.model_dump())

        await self.db.awrite(write, MODULE.module_id, replicate=Context(tenant))

    async def delete_record(self, tenant: str, index: str, record: str) -> None:
        def write(txn):
            info = _index(txn, tenant, index)
            if not txn.delete(RECORDS, (tenant, index, record)):
                raise VectorStoreError("Record not found", 404)
            info.count -= 1
            txn.put(INDEXES, (tenant, index), info.model_dump())

        await self.db.awrite(write, MODULE.module_id, replicate=Context(tenant))

    async def browse(self, tenant: str, index: str, *, cursor: str | None = None, limit: int = 50) -> RecordPage:
        if not 1 <= limit <= 100:
            raise VectorStoreError("limit must be between 1 and 100")
        if cursor is not None and (not cursor or len(cursor) > 128):
            raise VectorStoreError("Invalid cursor")

        def read(view):
            _index(view, tenant, index)
            lo, hi = keys.prefix_range(tenant, index)
            if cursor is not None:
                lo = keys.pack_key(tenant, index, cursor) + b"\x00"
            rows = view.range(RECORDS, lo=lo, hi=hi, limit=limit + 1)
            records = [VectorRecord.model_validate(row) for _, row in rows[:limit]]
            return RecordPage(records=records, next_cursor=records[-1].id if len(rows) > limit else None)

        return await self.db.aread(read)

    async def search(self, tenant: str, index: str, query: SearchQuery) -> list[SearchHit]:
        query = SearchQuery.model_validate(query.model_dump())
        stopped = threading.Event()

        def read(view):
            info = _index(view, tenant, index)
            _vector(info, query.vector)
            # Paged scans bound materialisation while keeping one consistent read snapshot.
            lo, hi = keys.prefix_range(tenant, index)

            def candidates():
                nonlocal lo
                while not stopped.is_set() and (rows := view.range(RECORDS, lo=lo, hi=hi, limit=128)):
                    for key, row in rows:
                        if stopped.is_set():
                            return
                        record = VectorRecord.model_validate(row)
                        if all(
                            k in record.metadata and _json_equal(record.metadata[k], v)
                            for k, v in query.metadata.items()
                        ):
                            yield SearchHit(record=record, score=_score(info.metric, query.vector, record.vector))
                    lo = keys.pack_key(*rows[-1][0]) + b"\x00"

            return heapq.nsmallest(query.limit, candidates(), key=lambda hit: (-hit.score, hit.record.id))

        try:
            return await self.db.aread(read)
        finally:
            stopped.set()
