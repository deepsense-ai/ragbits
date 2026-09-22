"""Application-supplied text embeddings over any vector storage backend."""

from __future__ import annotations

from typing import Protocol

from pydantic import Field, JsonValue, ValidationError

from .model import (
    Identifier,
    IndexInfo,
    IndexSpec,
    Model,
    RecordPage,
    SearchHit,
    SearchQuery,
    VectorRecord,
    VectorStore,
    VectorStoreError,
)


class EmbeddingStrategy(Protocol):
    """Return one vector per input, in order; query and document encodings may differ.

    The application owns the strategy's clients and lifetime. Implementations must support
    async cancellation and use the same embedding space for documents and queries.
    """

    async def embed_documents(self, texts: list[str]) -> list[list[float]]: ...
    async def embed_query(self, text: str) -> list[float]: ...


class TextRecord(Model):
    id: Identifier
    text: str = Field(min_length=1, max_length=100_000)
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class TextSearchQuery(Model):
    text: str = Field(min_length=1, max_length=100_000)
    limit: int = Field(default=10, ge=1, le=100, strict=True)
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class TextUpsert(Model):
    records: list[TextRecord] = Field(min_length=1, max_length=100)


class EmbeddingVectorStore:
    """Add text operations without changing the vector-only backend contract."""

    def __init__(self, store: VectorStore, embedding_strategy: EmbeddingStrategy):
        self.store = store
        self.embedding_strategy = embedding_strategy

    async def upsert_text(self, tenant: str, index: str, records: list[TextRecord]) -> None:
        records = TextUpsert(records=records).records
        if len({record.id for record in records}) != len(records):
            raise VectorStoreError("Duplicate record ids in batch")
        vectors = await self.embedding_strategy.embed_documents([record.text for record in records])
        if len(vectors) != len(records):
            raise VectorStoreError("Embedding strategy must return one vector per document")
        try:
            embedded = [VectorRecord(**record.model_dump(), vector=vector) for record, vector in zip(records, vectors)]
        except ValidationError as error:
            raise VectorStoreError("Embedding strategy returned an invalid vector") from error
        await self.store.upsert(tenant, index, embedded)

    async def search_text(self, tenant: str, index: str, query: TextSearchQuery) -> list[SearchHit]:
        query = TextSearchQuery.model_validate(query.model_dump())
        vector = await self.embedding_strategy.embed_query(query.text)
        try:
            embedded = SearchQuery(vector=vector, limit=query.limit, metadata=query.metadata)
        except ValidationError as error:
            raise VectorStoreError("Embedding strategy returned an invalid vector") from error
        return await self.store.search(tenant, index, embedded)

    async def indexes(self, tenant: str) -> list[IndexInfo]:
        return await self.store.indexes(tenant)

    async def create_index(self, tenant: str, spec: IndexSpec) -> IndexInfo:
        return await self.store.create_index(tenant, spec)

    async def delete_index(self, tenant: str, index: str) -> None:
        await self.store.delete_index(tenant, index)

    async def upsert(self, tenant: str, index: str, records: list[VectorRecord]) -> None:
        await self.store.upsert(tenant, index, records)

    async def delete_record(self, tenant: str, index: str, record: str) -> None:
        await self.store.delete_record(tenant, index, record)

    async def browse(self, tenant: str, index: str, *, cursor: str | None = None, limit: int = 50) -> RecordPage:
        return await self.store.browse(tenant, index, cursor=cursor, limit=limit)

    async def search(self, tenant: str, index: str, query: SearchQuery) -> list[SearchHit]:
        return await self.store.search(tenant, index, query)
