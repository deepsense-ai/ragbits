"""Vector indexes, storage and console inspection through a replaceable backend."""

from __future__ import annotations

from contextlib import asynccontextmanager

from rb2.config import default_tenant
from rb2.core.console_permissions import ConsolePermission
from rb2.core.extension import Extension

from .embedding import EmbeddingStrategy, EmbeddingVectorStore, TextRecord, TextSearchQuery
from .local import SCHEMA, LocalVectorStore, erase_tenant
from .model import (
    CONTRACT,
    IndexInfo,
    IndexSpec,
    RecordPage,
    SearchHit,
    SearchQuery,
    VectorRecord,
    VectorStore,
    VectorStoreError,
)
from .router import vector_router


def vector_store(
    *,
    store: VectorStore | None = None,
    embedding_strategy: EmbeddingStrategy | None = None,
    tenants: tuple[str, ...] | None = None,
) -> Extension:
    """Configure with ``app.use(vector_store())`` for local storage, or pass an external backend.

    Pass an embedding strategy to enable ``upsert_text`` and ``search_text``.
    Console tenants are explicitly configured; no end-user route can select a tenant. Application
    code accesses ``fastapi_app.state.vector_store`` and must pass its principal's tenant key.
    External backends and their tenant erasure/connection lifetime remain application-owned.
    """
    tenants = (default_tenant(),) if tenants is None else tuple(tenants)
    if not tenants or len(set(tenants)) != len(tenants) or any(not t.strip() or len(t) > 200 for t in tenants):
        raise ValueError("tenants must be unique, nonempty names of at most 200 characters")

    @asynccontextmanager
    async def lifespan(app):
        backend = store if store is not None else LocalVectorStore(app.state.db)
        app.state.vector_store = (
            EmbeddingVectorStore(backend, embedding_strategy) if embedding_strategy is not None else backend
        )
        try:
            yield
        finally:
            del app.state.vector_store

    return Extension(
        id="vector_store",
        console_permissions=(
            ConsolePermission("admin:vector_store:read", "Read vector indexes"),
            ConsolePermission("admin:vector_store:manage", "Manage vector indexes"),
        ),
        schema=SCHEMA if store is None else None,
        on_tenant_erase=erase_tenant if store is None else None,
        routers=[vector_router(tenants)],
        lifespan=lifespan,
        config=lambda: {"contract": CONTRACT},
    )


__all__ = [
    "CONTRACT",
    "EmbeddingStrategy",
    "EmbeddingVectorStore",
    "TextRecord",
    "TextSearchQuery",
    "IndexInfo",
    "IndexSpec",
    "LocalVectorStore",
    "RecordPage",
    "SearchHit",
    "SearchQuery",
    "VectorRecord",
    "VectorStore",
    "VectorStoreError",
    "vector_store",
]
