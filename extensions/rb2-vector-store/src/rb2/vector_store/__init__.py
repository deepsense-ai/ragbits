"""Vector indexes, storage and console inspection through a replaceable backend."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from rb2.ext import Console, ConsolePermission, Data, Erasure, Extension, Server, ServerContext, inert
from rb2.ext.config import default_tenant

from .embedding import EmbeddingStrategy, EmbeddingVectorStore, TextRecord, TextSearchQuery
from .local import SCHEMA, LocalVectorStore, erase_tenant
from .model import (
    CONTRACT,
    EXTENSION_ID,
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
    Console tenants are explicitly configured; no end-user route can select a tenant. The store is
    the extension's state (ADR 0256): application code reaches it with
    ``ExtensionState("vector_store")`` in a route or ``runtime.extension_state("vector_store")``,
    and must pass its principal's tenant key. External backends and their tenant
    erasure/connection lifetime remain application-owned.
    """
    tenants = (default_tenant(),) if tenants is None else tuple(tenants)
    if not tenants or len(set(tenants)) != len(tenants) or any(not t.strip() or len(t) > 200 for t in tenants):
        raise ValueError("tenants must be unique, nonempty names of at most 200 characters")

    @asynccontextmanager
    async def lifespan(ctx: ServerContext) -> AsyncIterator[VectorStore]:
        backend = store if store is not None else LocalVectorStore(ctx.db)
        served = EmbeddingVectorStore(backend, embedding_strategy) if embedding_strategy is not None else backend
        # Deprecated alias, kept for one release: application code that still reads
        # `fastapi_app.state.vector_store` should move to `ExtensionState("vector_store")` /
        # `runtime.extension_state("vector_store")` — the state this lifespan yields (ADR 0256).
        if ctx.app is not None:
            ctx.app.state.vector_store = served
        try:
            yield served
        finally:
            if ctx.app is not None and getattr(ctx.app.state, "vector_store", None) is served:
                del ctx.app.state.vector_store

    return Extension(
        EXTENSION_ID,
        data=Data(schema=SCHEMA, erasure=Erasure(tenant=erase_tenant)) if store is None else None,
        server=Server(routers=[vector_router(tenants)], lifespan=lifespan, config=lambda: {"contract": CONTRACT}),
        console=Console(
            permissions=(
                ConsolePermission("admin:vector_store:read", "Read vector indexes"),
                ConsolePermission("admin:vector_store:manage", "Manage vector indexes"),
            )
        ),
    )


def extension() -> Extension:
    """The entry point: installed, ``vector_store`` is inert until the application configures it with
    ``vector_store(...)`` (ADR 0104) — it serves nothing without that configuration."""
    return inert(EXTENSION_ID)


__all__ = [
    "extension",
    "EXTENSION_ID",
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
