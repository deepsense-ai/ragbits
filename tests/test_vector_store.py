"""Local storage invariants and the signed console contract."""

import pytest
import rb2
from fastapi.testclient import TestClient
from rb2.db import Database, apply_schemas
from rb2.serve import configuration
from rb2.vector_store import (
    IndexSpec,
    LocalVectorStore,
    SearchQuery,
    VectorRecord,
    VectorStoreError,
    vector_store,
)
from rb2.vector_store.local import MODULE, SCHEMA, erase_tenant


@pytest.fixture
def local(tmp_path):
    db = Database.open(tmp_path / "vectors.redb")
    apply_schemas(db, {MODULE.module_id: SCHEMA}, {MODULE.module_id: "rb2-vector-store"})
    try:
        yield LocalVectorStore(db)
    finally:
        db.close()


def record(id, vector=(1, 0), **kwargs):
    return VectorRecord(id=id, vector=list(vector), **kwargs)


@pytest.mark.asyncio
async def test_isolation_atomic_upsert_counts_and_pagination(local):
    await local.create_index("a", IndexSpec(id="docs", dimensions=2))
    await local.create_index("b", IndexSpec(id="docs", dimensions=3))
    with pytest.raises(VectorStoreError, match="already exists"):
        await local.create_index("a", IndexSpec(id="docs", dimensions=2))
    await local.upsert("a", "docs", [record("a"), record("b"), record("c")])
    await local.upsert("a", "docs", [record("a", text="replacement")])
    assert (await local.indexes("a"))[0].count == 3
    assert (await local.indexes("b"))[0].count == 0
    with pytest.raises(VectorStoreError, match="dimensions"):
        await local.upsert("a", "docs", [record("d"), record("e", [1])])
    with pytest.raises(VectorStoreError, match="Duplicate"):
        await local.upsert("a", "docs", [record("d"), record("d")])
    first = await local.browse("a", "docs", limit=2)
    assert [r.id for r in first.records] == ["a", "b"]
    assert first.records[0].text == "replacement"
    assert first.next_cursor == "b"
    second = await local.browse("a", "docs", cursor=first.next_cursor, limit=2)
    assert [r.id for r in second.records] == ["c"]
    assert second.next_cursor is None
    await local.delete_record("a", "docs", "a")
    assert (await local.indexes("a"))[0].count == 2
    await local.delete_index("a", "docs")
    assert await local.indexes("a") == []
    assert len(await local.indexes("b")) == 1
    with pytest.raises(VectorStoreError, match="not found"):
        await local.browse("a", "docs")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "metric, expected", [("cosine", [1, 0, -1]), ("dot", [2, 0, -1]), ("euclidean", [-1, -(2**0.5), -2])]
)
async def test_search_scores_filters_and_validation(local, metric, expected):
    await local.create_index("a", IndexSpec(id="docs", dimensions=2, metric=metric))
    await local.upsert(
        "a", "docs", [record("a", [2, 0], metadata={"kind": "guide"}), record("b", [0, 1]), record("c", [-1, 0])]
    )
    hits = await local.search("a", "docs", SearchQuery(vector=[1, 0]))
    assert [h.record.id for h in hits] == ["a", "b", "c"]
    assert [h.score for h in hits] == pytest.approx(expected)
    assert [
        h.record.id for h in await local.search("a", "docs", SearchQuery(vector=[1, 0], metadata={"kind": "guide"}))
    ] == ["a"]
    assert await local.search("a", "docs", SearchQuery(vector=[1, 0], metadata={"missing": None})) == []
    with pytest.raises(VectorStoreError, match="dimensions"):
        await local.search("a", "docs", SearchQuery(vector=[1]))
    if metric == "cosine":
        with pytest.raises(VectorStoreError, match="nonzero"):
            await local.upsert("a", "docs", [record("zero", [0, 0])])
        with pytest.raises(VectorStoreError, match="nonzero"):
            await local.search("a", "docs", SearchQuery(vector=[0, 0]))


@pytest.mark.asyncio
async def test_search_crosses_scan_pages_and_ties_are_stable(local):
    await local.create_index("a", IndexSpec(id="docs", dimensions=2))
    for batch in range(3):
        await local.upsert("a", "docs", [record(f"{batch * 100 + i:03}") for i in range(100)])
    hits = await local.search("a", "docs", SearchQuery(vector=[1, 0], limit=3))
    assert [h.record.id for h in hits] == ["000", "001", "002"]
    assert (await local.indexes("a"))[0].count == 300


@pytest.mark.asyncio
async def test_tenant_erasure_and_persistence(tmp_path):
    path = tmp_path / "persistent.redb"
    db = Database.open(path)
    apply_schemas(db, {MODULE.module_id: SCHEMA}, {MODULE.module_id: "rb2-vector-store"})
    store = LocalVectorStore(db)
    for tenant in ("a", "b"):
        await store.create_index(tenant, IndexSpec(id="docs", dimensions=2))
        await store.upsert(tenant, "docs", [record("one")])
    db.close()
    db = Database.open(path)
    try:
        store = LocalVectorStore(db)
        assert (await store.indexes("a"))[0].count == 1
        await db.awrite(lambda txn: erase_tenant(txn, "a"), MODULE.module_id)
        assert await store.indexes("a") == []
        assert (await store.browse("b", "docs")).records[0].id == "one"
    finally:
        db.close()


@pytest.fixture
def client(db, monkeypatch, launcher):
    monkeypatch.setattr(configuration, "discover_extensions", lambda: {})
    app = rb2.create_app()
    app.use(vector_store(tenants=("vectors-test", "other")))
    with TestClient(app.fastapi(db=db)) as client:
        client.read = launcher.headers("vector-store-read")
        client.manage = launcher.headers("vector-store-manage")
        yield client


BASE = "/api/console/vector-store"
QUERY = "?tenant=vectors-test"


@pytest.mark.parametrize(
    "method,path,body,scope",
    [
        ("GET", "", None, "read"),
        ("GET", "/indexes", None, "read"),
        ("POST", "/indexes", {"id": "new", "dimensions": 2}, "manage"),
        ("DELETE", "/indexes/new", None, "manage"),
        ("GET", "/indexes/new/records", None, "read"),
        ("PUT", "/indexes/new/records", {"records": [record("a").model_dump()]}, "manage"),
        ("DELETE", "/indexes/new/records/a", None, "manage"),
        ("POST", "/indexes/new/search", {"vector": [1, 0]}, "read"),
    ],
)
def test_each_route_requires_its_own_signed_scope(client, launcher, method, path, body, scope):
    url = BASE + path + QUERY
    for headers in (
        {},
        getattr(client, "manage" if scope == "read" else "read"),
        launcher.headers("admin"),
        launcher.headers("vector-store-" + scope, aud="another-instance"),
    ):
        assert client.request(method, url, json=body, headers=headers).status_code == 401
    assert client.request(method, url, json=body, headers=getattr(client, scope)).status_code != 401


def test_console_roundtrip_and_invalid_inputs(client):
    assert client.get(BASE, headers=client.read).json()["contract"] == "ragbits.vector-store.v1"
    index = BASE + "/indexes"
    created = client.post(index + QUERY, headers=client.manage, json={"id": "roundtrip", "dimensions": 2})
    assert created.status_code == 201
    path = index + "/roundtrip"
    assert (
        client.put(
            path + "/records" + QUERY, headers=client.manage, json={"records": [record("a").model_dump()]}
        ).status_code
        == 200
    )
    assert client.get(path + "/records" + QUERY, headers=client.read).json()["records"][0]["id"] == "a"
    assert (
        client.post(path + "/search" + QUERY, headers=client.read, json={"vector": [1, 0]}).json()["hits"][0]["score"]
        == 1
    )
    assert client.get(index + "?tenant=unconfigured", headers=client.read).status_code == 404
    assert client.get(path + "/records?tenant=other", headers=client.read).status_code == 404
    for body in ({"vector": [1]}, {"vector": [0, 0]}, {"vector": [1, 0], "limit": 101}, {"vector": ["NaN", 1]}):
        assert client.post(path + "/search" + QUERY, headers=client.read, json=body).status_code == 422
    assert client.delete(path + QUERY, headers=client.manage).status_code == 200


def test_external_backend_is_used_without_local_schema(db, monkeypatch, launcher):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(configuration, "discover_extensions", lambda: {})
    backend = AsyncMock()
    backend.indexes.return_value = []
    extension = vector_store(store=backend, tenants=("external",))
    assert extension.schema is None
    app = rb2.create_app()
    app.use(extension)
    with TestClient(app.fastapi(db=db)) as client:
        assert client.app.state.runtime.extension_state("vector_store") is backend
        response = client.get(BASE + "/indexes?tenant=external", headers=launcher.headers("vector-store-read"))
        assert response.json() == {"indexes": [], "index_count": 0, "record_count": 0}
    backend.indexes.assert_awaited_once_with("external")


@pytest.mark.asyncio
async def test_metadata_filters_distinguish_booleans_from_numbers(local):
    await local.create_index("a", IndexSpec(id="docs", dimensions=2))
    await local.upsert("a", "docs", [record("a", metadata={"nested": {"active": True}})])
    assert await local.search("a", "docs", SearchQuery(vector=[1, 0], metadata={"nested": {"active": 1}})) == []


@pytest.mark.asyncio
async def test_cancelled_search_stops_its_worker(local, monkeypatch):
    import asyncio
    import threading

    import rb2.vector_store.local as implementation

    await local.create_index("a", IndexSpec(id="docs", dimensions=2))
    await local.upsert("a", "docs", [record(str(i)) for i in range(100)])
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    calls = []
    score = implementation._score
    aread = local.db.aread

    def slow_score(*args):
        calls.append(1)
        started.set()
        assert release.wait(3)
        return score(*args)

    async def observed_read(fn):
        def read(view):
            try:
                return fn(view)
            finally:
                finished.set()

        return await aread(read)

    monkeypatch.setattr(implementation, "_score", slow_score)
    monkeypatch.setattr(local.db, "aread", observed_read)
    task = asyncio.create_task(local.search("a", "docs", SearchQuery(vector=[1, 0])))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    assert await asyncio.to_thread(finished.wait, 3)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_embedding_strategy_text_roundtrip_and_vector_bypass(local):
    from unittest.mock import AsyncMock

    from rb2.vector_store import EmbeddingVectorStore, TextRecord, TextSearchQuery

    strategy = AsyncMock()
    strategy.embed_documents.return_value = [[1, 0], [0, 1]]
    strategy.embed_query.return_value = [1, 0]
    store = EmbeddingVectorStore(local, strategy)
    await store.create_index("a", IndexSpec(id="docs", dimensions=2))
    await store.upsert_text("a", "docs", [TextRecord(id="a", text="hello"), TextRecord(id="b", text="world")])
    hits = await store.search_text("a", "docs", TextSearchQuery(text="greeting", limit=1))
    assert hits[0].record.text == "hello"
    strategy.embed_documents.assert_awaited_once_with(["hello", "world"])
    strategy.embed_query.assert_awaited_once_with("greeting")
    await store.upsert("a", "docs", [record("c")])
    await store.search("a", "docs", SearchQuery(vector=[1, 0]))
    assert strategy.embed_documents.await_count == strategy.embed_query.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("vectors", [[[1, 0]], [[1, 0], [1]], [[1, 0], [float("nan"), 0]]])
async def test_invalid_embeddings_never_partially_write(local, vectors):
    from unittest.mock import AsyncMock

    from rb2.vector_store import EmbeddingVectorStore, TextRecord

    await local.create_index("a", IndexSpec(id="docs", dimensions=2))
    strategy = AsyncMock()
    strategy.embed_documents.return_value = vectors
    store = EmbeddingVectorStore(local, strategy)
    with pytest.raises(VectorStoreError):
        await store.upsert_text("a", "docs", [TextRecord(id="a", text="a"), TextRecord(id="b", text="b")])
    assert (await local.indexes("a"))[0].count == 0


@pytest.mark.asyncio
async def test_embedding_cancellation_and_failure_do_not_write():
    import asyncio
    from unittest.mock import AsyncMock

    from rb2.vector_store import EmbeddingVectorStore, TextRecord

    for error in (RuntimeError("provider unavailable"), asyncio.CancelledError()):
        backend, strategy = AsyncMock(), AsyncMock()
        strategy.embed_documents.side_effect = error
        with pytest.raises(type(error)):
            await EmbeddingVectorStore(backend, strategy).upsert_text("a", "docs", [TextRecord(id="a", text="a")])
        backend.upsert.assert_not_awaited()


@pytest.mark.parametrize("external", [False, True])
def test_configured_embeddings_over_console(db, monkeypatch, launcher, external):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(configuration, "discover_extensions", lambda: {})
    strategy = AsyncMock()
    strategy.embed_documents.return_value = [[1, 0]]
    strategy.embed_query.return_value = [1, 0]
    backend = AsyncMock() if external else None
    if backend is not None:
        backend.search.return_value = []
    app = rb2.create_app()
    app.use(vector_store(store=backend, embedding_strategy=strategy, tenants=("vectors-test",)))
    with TestClient(app.fastapi(db=db)) as client:
        manage, read = launcher.headers("vector-store-manage"), launcher.headers("vector-store-read")
        if not external:
            assert (
                client.post(BASE + "/indexes" + QUERY, headers=manage, json={"id": "docs", "dimensions": 2}).status_code
                == 201
            )
        path = BASE + "/indexes/docs"
        assert (
            client.put(
                path + "/records" + QUERY,
                headers=manage,
                json={"records": [{"id": "a", "text": "hello", "metadata": {"kind": "guide"}}]},
            ).status_code
            == 200
        )
        response = client.post(
            path + "/search" + QUERY, headers=read, json={"text": "greeting", "metadata": {"kind": "guide"}}
        )
        assert response.status_code == 200
        if external:
            backend.upsert.assert_awaited_once_with(
                "vectors-test", "docs", [record("a", text="hello", metadata={"kind": "guide"})]
            )
            backend.search.assert_awaited_once_with(
                "vectors-test", "docs", SearchQuery(vector=[1, 0], metadata={"kind": "guide"})
            )
        else:
            assert response.json()["hits"][0]["record"]["text"] == "hello"
    strategy.embed_documents.assert_awaited_once_with(["hello"])
    strategy.embed_query.assert_awaited_once_with("greeting")


def test_text_operations_require_strategy(client):
    for method, suffix, body in (
        ("PUT", "/records", {"records": [{"id": "a", "text": "hello"}]}),
        ("POST", "/search", {"text": "hello"}),
    ):
        response = client.request(
            method,
            BASE + "/indexes/docs" + suffix + QUERY,
            json=body,
            headers=client.manage if method == "PUT" else client.read,
        )
        assert response.status_code == 422
        assert "embedding strategy" in response.json()["detail"]
