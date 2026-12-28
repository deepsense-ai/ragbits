import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from ragbits.core.embeddings.dense import NoopEmbedder
from ragbits.core.vector_stores.in_memory import InMemoryVectorStore
from ragbits.document_search.documents.document import DocumentMeta, DocumentType
from ragbits.document_search.ingestion.enrichers.router import ElementEnricherRouter
from ragbits.document_search.ingestion.parsers.base import TextDocumentParser
from ragbits.document_search.ingestion.parsers.exceptions import ParserNotFoundError
from ragbits.document_search.ingestion.parsers.router import DocumentParserRouter
from ragbits.document_search.ingestion.strategies.base import IngestStrategy
from ragbits.document_search.ingestion.strategies.batched import BatchedIngestStrategy
from ragbits.document_search.ingestion.strategies.ray import (
    RayDistributedIngestStrategy,
    _init_local_ray_under_uv_run,
)
from ragbits.document_search.ingestion.strategies.sequential import SequentialIngestStrategy


@pytest.fixture(
    name="ingest_strategy",
    params=[
        SequentialIngestStrategy(num_retries=0),
        BatchedIngestStrategy(batch_size=2, num_retries=0),
        RayDistributedIngestStrategy(batch_size=1, enrich_batch_size=2, index_batch_size=2, num_retries=0),
    ],
    ids=["SequentialIngestStrategy", "BatchedIngestStrategy", "RayDistributedIngestStrategy"],
)
def ingest_strategy_fixture(request: pytest.FixtureRequest) -> IngestStrategy:
    return request.param


async def test_ingest_strategy_call(ingest_strategy: IngestStrategy) -> None:
    documents = [
        DocumentMeta.from_literal("Name of Peppa's brother is George"),
        DocumentMeta.from_literal("Name of Peppa's mother is Mummy Pig"),
        DocumentMeta.from_literal("Name of Peppa's father is Daddy Pig"),
        DocumentMeta.from_literal("Name of Peppa's grandfather is Grandpa Pig"),
        DocumentMeta.from_literal("Name of Peppa's grandmother is Granny Pig"),
    ]
    vector_store = InMemoryVectorStore(embedder=NoopEmbedder())
    parser_router = DocumentParserRouter({DocumentType.TXT: TextDocumentParser()})
    enricher_router = ElementEnricherRouter()

    results = await ingest_strategy(
        documents=documents,
        vector_store=vector_store,
        parser_router=parser_router,
        enricher_router=enricher_router,
    )

    assert len(results.successful) == 5
    assert len(results.failed) == 0


async def test_ingest_strategy_call_fail(ingest_strategy: IngestStrategy) -> None:
    documents = [
        DocumentMeta.from_literal("Name of Peppa's brother is George"),
        DocumentMeta.from_literal("Name of Peppa's mother is Mummy Pig"),
        DocumentMeta.from_literal("Name of Peppa's father is Daddy Pig"),
        DocumentMeta.from_local_path(Path(__file__).parent.parent / "assets" / "img" / "transformers_paper_page.png"),
        DocumentMeta.from_local_path(Path(__file__).parent.parent / "assets" / "pdf" / "transformers_paper_page.pdf"),
    ]
    vector_store = InMemoryVectorStore(embedder=NoopEmbedder())
    parser_router = DocumentParserRouter()
    parser_router._parsers = {DocumentType.TXT: TextDocumentParser()}
    enricher_router = ElementEnricherRouter()

    results = await ingest_strategy(
        documents=documents,
        vector_store=vector_store,
        parser_router=parser_router,
        enricher_router=enricher_router,
    )

    assert len(results.successful) == 3
    assert len(results.failed) == 2

    for result in results.successful:
        assert result.num_elements == 1
        assert result.error is None

    for result in results.failed:
        assert result.num_elements == 0
        assert result.error is not None
        assert result.error.type == ParserNotFoundError
        assert result.error.stacktrace.startswith("Traceback")
        assert "No parser found for the document type" in result.error.stacktrace
        assert "No parser found for the document type" in result.error.message


async def test_batched_ingest_strategy_rejects_zero_batch_size() -> None:
    documents = [
        DocumentMeta.from_literal("Name of Peppa's brother is George"),
        DocumentMeta.from_literal("Name of Peppa's mother is Mummy Pig"),
    ]
    vector_store = InMemoryVectorStore(embedder=NoopEmbedder())
    ingest_strategy = BatchedIngestStrategy(batch_size=0, num_retries=0)

    with pytest.raises(ValueError, match="batch_size must be positive"):
        await ingest_strategy(
            documents=documents,
            vector_store=vector_store,
            parser_router=DocumentParserRouter({DocumentType.TXT: TextDocumentParser()}),
            enricher_router=ElementEnricherRouter(),
        )

    assert await vector_store.list() == []


async def test_batched_ingest_strategy_fails_documents_on_zero_index_batch_size() -> None:
    documents = [
        DocumentMeta.from_literal("Name of Peppa's brother is George"),
        DocumentMeta.from_literal("Name of Peppa's mother is Mummy Pig"),
    ]
    vector_store = InMemoryVectorStore(embedder=NoopEmbedder())
    ingest_strategy = BatchedIngestStrategy(index_batch_size=0, num_retries=0)

    results = await ingest_strategy(
        documents=documents,
        vector_store=vector_store,
        parser_router=DocumentParserRouter({DocumentType.TXT: TextDocumentParser()}),
        enricher_router=ElementEnricherRouter(),
    )

    # Indexing errors per doc
    assert len(results.successful) == 0
    assert len(results.failed) == 2
    assert all(result.error is not None and result.error.type is ValueError for result in results.failed)
    assert await vector_store.list() == []


@pytest.mark.parametrize(
    ("env", "initialized", "running_cluster", "expected"),
    [
        ({"UV": "uv"}, False, None, True),
        ({}, False, None, False),
        ({"UV": "uv"}, True, None, False),
        ({"UV": "uv"}, False, "127.0.0.1:6379", False),
        ({"UV": "uv", "RAY_ADDRESS": "10.0.0.1:6379"}, False, None, False),
    ],
    ids=["uv_run", "no_uv", "initialized", "running_cluster", "ray_address"],
)
def test_local_ray_workers_use_driver_environment_under_uv_run(
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
    initialized: bool,
    running_cluster: str | None,
    expected: bool,
) -> None:
    for name in ("UV", "RAY_ADDRESS"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    with (
        patch("ray.is_initialized", return_value=initialized),
        patch("ray._private.utils.read_ray_address", return_value=running_cluster),
        patch("ray.init") as init,
    ):
        _init_local_ray_under_uv_run()

    assert init.called is expected
    if expected:
        assert init.call_args.kwargs["runtime_env"] == {
            "env_vars": {"UV_PROJECT_ENVIRONMENT": sys.prefix, "UV_NO_SYNC": "1"}
        }
