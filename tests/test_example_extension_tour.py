"""`examples/extension_tour`'s help-centre index: a search never sees it created but not yet filled."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest
from rb2.core.registration import clear_registry
from rb2.db import Database, apply_schemas
from rb2.vector_store import EmbeddingVectorStore, LocalVectorStore, TextSearchQuery
from rb2.vector_store.local import MODULE, SCHEMA

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "extension_tour"


@pytest.fixture
def tour(monkeypatch: pytest.MonkeyPatch):
    """The example's `server` module, imported fresh and removed again afterwards."""
    clear_registry()
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.syspath_prepend(str(EXAMPLE))
    stale = {name: sys.modules.pop(name) for name in ("scripted_model", "server") if name in sys.modules}
    spec = importlib.util.spec_from_file_location("server", EXAMPLE / "server.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["server"] = module
    spec.loader.exec_module(module)
    yield module
    for name in ("scripted_model", "server"):
        sys.modules.pop(name, None)
    sys.modules.update(stale)
    clear_registry()


class GatedEmbedder:
    """The example's embedder, with document embedding held until the test opens the gate."""

    def __init__(self, inner, *, fail_first: bool = False) -> None:
        self.inner = inner
        self.gate = asyncio.Event()
        self.fail_first = fail_first

    async def embed_documents(self, texts):
        await self.gate.wait()
        if self.fail_first:
            self.fail_first = False
            raise RuntimeError("embedding provider unavailable")
        return await self.inner.embed_documents(texts)

    async def embed_query(self, text):
        return await self.inner.embed_query(text)


@pytest.fixture
def store(tour: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db = Database.open(tmp_path / "vectors.redb")
    apply_schemas(db, {MODULE.module_id: SCHEMA}, {MODULE.module_id: "rb2-vector-store"})
    embedder = GatedEmbedder(tour.HashingEmbedder())
    monkeypatch.setattr(tour, "_help_store", EmbeddingVectorStore(LocalVectorStore(db), embedder))
    try:
        yield tour._help_store, embedder
    finally:
        db.close()


async def _search(tour: ModuleType, tenant: str) -> list:
    """What `search_docs` does, minus the turn context."""
    await tour._ensure_index(tenant)
    return await tour._help_store.search_text(tenant, "help-centre", TextSearchQuery(text="reset password", limit=3))


@pytest.mark.asyncio
async def test_a_search_during_the_initial_fill_waits_for_it(tour, store) -> None:
    help_store, embedder = store
    seeding = asyncio.create_task(tour._ensure_index("t1"))
    while not await help_store.indexes("t1"):  # the index is created; its upsert is held at the gate
        await asyncio.sleep(0)
    searching = asyncio.create_task(_search(tour, "t1"))
    await asyncio.sleep(0.05)
    assert not searching.done(), "a search returned while the index was still empty"
    embedder.gate.set()
    await seeding
    hits = await searching
    assert hits and hits[0].record.id == "reset-password"


@pytest.mark.asyncio
async def test_concurrent_first_turns_on_a_new_tenant_create_the_index_once(tour, store) -> None:
    _, embedder = store
    embedder.gate.set()
    results = await asyncio.gather(*(_search(tour, "t2") for _ in range(3)))
    assert all(hits and hits[0].record.id == "reset-password" for hits in results)


@pytest.mark.asyncio
async def test_an_index_left_empty_by_a_failed_fill_is_filled_on_the_next_search(tour, store) -> None:
    help_store, embedder = store
    embedder.fail_first = True
    embedder.gate.set()
    with pytest.raises(RuntimeError):
        await tour._ensure_index("t3")
    assert (await help_store.indexes("t3"))[0].count == 0
    hits = await _search(tour, "t3")
    assert hits and hits[0].record.id == "reset-password"
