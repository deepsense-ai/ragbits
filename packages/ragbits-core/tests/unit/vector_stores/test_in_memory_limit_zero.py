from uuid import uuid4

from ragbits.core.embeddings.dense.noop import NoopEmbedder
from ragbits.core.vector_stores.base import VectorStoreEntry
from ragbits.core.vector_stores.in_memory import InMemoryVectorStore


async def test_in_memory_list_limit_zero_returns_empty() -> None:
    store = InMemoryVectorStore(embedder=NoopEmbedder())
    await store.store(
        [
            VectorStoreEntry(id=uuid4(), text="first"),
            VectorStoreEntry(id=uuid4(), text="second"),
        ]
    )

    assert await store.list(limit=0) == []
    assert await store.list(offset=1, limit=0) == []
