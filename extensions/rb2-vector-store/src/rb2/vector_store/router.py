"""Fixed, signed console operations; tenant selection is restricted to the configured catalog."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from rb2.ext.http import extension_state, launcher_only

from .embedding import EmbeddingVectorStore, TextSearchQuery, TextUpsert
from .model import CONTRACT, EXTENSION_ID, Identifier, IndexSpec, SearchQuery, Upsert, VectorStore, VectorStoreError


def vector_router(tenants: tuple[str, ...]) -> APIRouter:
    router = APIRouter(prefix="/api/console/vector-store", tags=["vector-store"])
    read = [Depends(launcher_only("vector-store-read"))]
    manage = [Depends(launcher_only("vector-store-manage"))]

    def backend(request: Request) -> VectorStore:
        return extension_state(request, EXTENSION_ID)

    def tenant_key(tenant: str) -> str:
        if tenant not in tenants:
            raise HTTPException(404, "Tenant is not configured for vector store administration")
        return tenant

    async def call(operation):
        try:
            return await operation
        except VectorStoreError as error:
            raise HTTPException(error.status, str(error)) from error

    @router.get("", dependencies=read)
    async def describe():
        return {"contract": CONTRACT, "tenants": tenants}

    @router.get("/indexes", dependencies=read)
    async def indexes(request: Request, tenant: str = Depends(tenant_key)):
        indexes = await call(backend(request).indexes(tenant))
        return {"indexes": indexes, "index_count": len(indexes), "record_count": sum(i.count for i in indexes)}

    @router.post("/indexes", dependencies=manage, status_code=201)
    async def create(request: Request, body: IndexSpec, tenant: str = Depends(tenant_key)):
        return await call(backend(request).create_index(tenant, body))

    @router.delete("/indexes/{index}", dependencies=manage)
    async def delete(request: Request, index: Identifier, tenant: str = Depends(tenant_key)):
        await call(backend(request).delete_index(tenant, index))
        return {"status": "ok"}

    @router.get("/indexes/{index}/records", dependencies=read)
    async def browse(
        request: Request,
        index: Identifier,
        tenant: str = Depends(tenant_key),
        cursor: str | None = Query(None, min_length=1, max_length=2048),
        limit: int = Query(50, ge=1, le=100),
    ):
        return await call(backend(request).browse(tenant, index, cursor=cursor, limit=limit))

    @router.put("/indexes/{index}/records", dependencies=manage)
    async def upsert(request: Request, index: Identifier, body: Upsert | TextUpsert, tenant: str = Depends(tenant_key)):
        store = backend(request)
        if isinstance(body, TextUpsert):
            if not isinstance(store, EmbeddingVectorStore):
                raise HTTPException(422, "Text operations require an embedding strategy")
            await call(store.upsert_text(tenant, index, body.records))
        else:
            await call(store.upsert(tenant, index, body.records))
        return {"status": "ok"}

    @router.delete("/indexes/{index}/records/{record}", dependencies=manage)
    async def delete_record(request: Request, index: Identifier, record: Identifier, tenant: str = Depends(tenant_key)):
        await call(backend(request).delete_record(tenant, index, record))
        return {"status": "ok"}

    @router.post("/indexes/{index}/search", dependencies=read)
    async def search(
        request: Request, index: Identifier, body: SearchQuery | TextSearchQuery, tenant: str = Depends(tenant_key)
    ):
        store = backend(request)
        if isinstance(body, TextSearchQuery):
            if not isinstance(store, EmbeddingVectorStore):
                raise HTTPException(422, "Text operations require an embedding strategy")
            return {"hits": await call(store.search_text(tenant, index, body))}
        return {"hits": await call(store.search(tenant, index, body))}

    return router
