"""The backend-neutral vector store contract. Scores always rank higher first."""

from __future__ import annotations

from typing import Annotated, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, JsonValue

#: The durable extension id (ADR 0020): the entry-point name, the disable key, the storage
#: module id of the local backend's tables and the id its state is published under (ADR 0256).
EXTENSION_ID = "vector_store"
CONTRACT = "ragbits.vector-store.v1"
Identifier = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")]
Coordinate = Annotated[float, Field(allow_inf_nan=False, ge=-1e100, le=1e100)]
Vector = Annotated[list[Coordinate], Field(min_length=1, max_length=16384)]
Metric = Literal["cosine", "dot", "euclidean"]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class IndexSpec(Model):
    id: Identifier
    dimensions: int = Field(ge=1, le=16384, strict=True)
    metric: Metric = "cosine"
    description: str = Field(default="", max_length=1000)


class IndexInfo(IndexSpec):
    count: int = Field(ge=0)


class VectorRecord(Model):
    id: Identifier
    vector: Vector
    text: str = Field(default="", max_length=100_000)
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class RecordPage(Model):
    records: list[VectorRecord]
    next_cursor: str | None = None


class SearchQuery(Model):
    vector: Vector
    limit: int = Field(default=10, ge=1, le=100, strict=True)
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class SearchHit(Model):
    record: VectorRecord
    score: float


class Upsert(Model):
    records: list[VectorRecord] = Field(min_length=1, max_length=100)


class VectorStoreError(ValueError):
    """A safe, operator-readable refusal from a backend."""

    def __init__(self, detail: str, status: int = 422):
        super().__init__(detail)
        self.status = status


class VectorStore(Protocol):
    """Implement with an external database client, or use LocalVectorStore.

    Every operation is tenant-scoped. Index creation refuses duplicates (409), missing indexes
    raise 404, upserts replace records atomically and validate dimensions before any write.
    Browse cursors are opaque and exclusive. Metadata filters match every supplied top-level
    key by JSON equality. Search scores are cosine similarity, dot product or negative Euclidean
    distance; ties sort by record id. Backends own connection lifetime; the extension borrows them.
    """

    async def indexes(self, tenant: str) -> list[IndexInfo]: ...
    async def create_index(self, tenant: str, spec: IndexSpec) -> IndexInfo: ...
    async def delete_index(self, tenant: str, index: str) -> None: ...
    async def upsert(self, tenant: str, index: str, records: list[VectorRecord]) -> None: ...
    async def delete_record(self, tenant: str, index: str, record: str) -> None: ...
    async def browse(self, tenant: str, index: str, *, cursor: str | None = None, limit: int = 50) -> RecordPage: ...
    async def search(self, tenant: str, index: str, query: SearchQuery) -> list[SearchHit]: ...
