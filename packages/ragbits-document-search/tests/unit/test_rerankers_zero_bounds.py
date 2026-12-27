from unittest.mock import AsyncMock, MagicMock, patch

from ragbits.core.llms.mock import MockLLM
from ragbits.document_search.documents.document import DocumentMeta
from ragbits.document_search.documents.element import TextElement
from ragbits.document_search.retrieval.rerankers.answerai import AnswerAIReranker
from ragbits.document_search.retrieval.rerankers.base import RerankerOptions
from ragbits.document_search.retrieval.rerankers.litellm import LiteLLMReranker, LiteLLMRerankerOptions
from ragbits.document_search.retrieval.rerankers.llm import LLMReranker, LLMRerankerOptions
from ragbits.document_search.retrieval.rerankers.rrf import ReciprocalRankFusionReranker


def _make_elements() -> list[TextElement]:
    doc = DocumentMeta.create_text_document_from_literal("content")
    return [
        TextElement(document_meta=doc, content="first", key="first"),
        TextElement(document_meta=doc, content="second", key="second"),
    ]


async def test_rrf_reranker_top_n_zero_returns_empty() -> None:
    elements = _make_elements()
    reranker = ReciprocalRankFusionReranker()
    result = await reranker.rerank([elements, list(reversed(elements))], "query", RerankerOptions(top_n=0))
    assert result == []


async def test_rrf_reranker_threshold_filters_lower_scores() -> None:
    elements = _make_elements()
    reranker = ReciprocalRankFusionReranker()
    result = await reranker.rerank([elements, list(reversed(elements))], "query", RerankerOptions(score_threshold=1.0))
    assert result == []


async def test_answerai_reranker_zero_top_n_and_zero_threshold() -> None:
    elements = _make_elements()
    doc_neg = MagicMock()
    doc_neg.doc_id = 0
    neg = MagicMock()
    neg.document = doc_neg
    neg.score = -0.2
    doc_pos = MagicMock()
    doc_pos.doc_id = 1
    pos = MagicMock()
    pos.document = doc_pos
    pos.score = 0.4

    with patch(
        "ragbits.document_search.retrieval.rerankers.answerai.AnswerReranker",
        return_value=MagicMock(rank=MagicMock(return_value=[pos, neg])),
    ):
        reranker = AnswerAIReranker(model="test-model")
        res_zero_top = await reranker.rerank([elements], "query", RerankerOptions(top_n=0))
        assert res_zero_top == []

        res_zero_thresh = await reranker.rerank([elements], "query", RerankerOptions(score_threshold=0.0))
        assert [el.content for el in res_zero_thresh] == ["second"]


async def test_litellm_reranker_zero_top_n_and_zero_threshold() -> None:
    elements = _make_elements()
    fake_response = MagicMock(
        results=[
            {"index": 0, "relevance_score": -0.1},
            {"index": 1, "relevance_score": 0.5},
        ]
    )
    reranker = LiteLLMReranker(model="cohere/rerank-v3")
    target = "ragbits.document_search.retrieval.rerankers.litellm.litellm.arerank"
    with patch(target, new=AsyncMock(return_value=fake_response)) as mock_arerank:
        res_zero_top = await reranker.rerank([elements], "query", LiteLLMRerankerOptions(top_n=0))
        assert res_zero_top == []
        mock_arerank.assert_not_awaited()

        res_zero_thresh = await reranker.rerank([elements], "query", LiteLLMRerankerOptions(score_threshold=0.0))
        assert [el.content for el in res_zero_thresh] == ["second"]


async def test_llm_reranker_zero_top_n_and_zero_threshold() -> None:
    elements = _make_elements()
    llm = MockLLM()
    with patch.object(llm, "get_token_id", return_value=1):
        reranker = LLMReranker(llm=llm)

    with patch.object(reranker, "_score_elements", new=AsyncMock(return_value=[-0.5, 0.25])):
        res_zero_thresh = await reranker.rerank([elements], "query", LLMRerankerOptions(score_threshold=0.0))
        assert [el.content for el in res_zero_thresh] == ["second"]

        res_zero_top = await reranker.rerank([elements], "query", LLMRerankerOptions(top_n=0))
        assert res_zero_top == []
