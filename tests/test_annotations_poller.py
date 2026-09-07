"""Reading configured dimensions back from the launcher: what the instance does when it can't.

The poller runs beside a serving process, so most of what matters here is failure behaviour — an
unreachable launcher, a refusal, a document this version cannot read — and in every case the answer
is the same: keep classifying with what is already loaded, and say so once.

Driven over ``httpx.MockTransport`` rather than a socket, the shape ``tests/test_history_drain.py``
uses for the aggregate's client.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest
from rb2.annotations import Annotator
from rb2.annotations.llm import AnnotationsDocument, DimensionSpec
from rb2.annotations.poller import DimensionPoller
from rb2.annotations.serve import DimensionProvider

MODEL = "openai:gpt-4o-mini"


def _document(revision: int, *names: str) -> dict:
    return AnnotationsDocument(
        revision=revision,
        dimensions=[DimensionSpec(name=name, labels=("a", "b"), prompt="pick one") for name in names],
    ).model_dump()


class _Launcher:
    """A scripted launcher: one response per call, and a log of what was asked."""

    def __init__(self, *responses: httpx.Response) -> None:
        self._responses = list(responses)
        self.requests: list[httpx.Request] = []

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return self._responses.pop(0) if self._responses else httpx.Response(500)

        return httpx.MockTransport(handle)


def _poller(provider: DimensionProvider, launcher: _Launcher, monkeypatch) -> DimensionPoller:
    # Dimensions are built with an injected model, so no test here wants a provider key.
    import pydantic_ai

    real = pydantic_ai.Agent
    monkeypatch.setattr(
        pydantic_ai, "Agent", lambda _model, **kwargs: real(pydantic_ai.models.test.TestModel(), **kwargs)
    )
    client = httpx.AsyncClient(transport=launcher.transport(), base_url="http://launcher")
    return DimensionPoller(provider, "http://launcher", "token", interval_s=30.0, client=client)


def test_a_document_is_applied_and_its_revision_remembered(monkeypatch):
    launcher = _Launcher(httpx.Response(200, json=_document(3, "mood"), headers={"ETag": '"3"'}))
    provider = DimensionProvider()
    poller = _poller(provider, launcher, monkeypatch)

    assert asyncio.run(poller.refresh_once()) is True

    assert sorted(provider.snapshot()) == ["mood"]
    assert launcher.requests[0].headers.get("authorization") == "Bearer token"
    assert "if-none-match" not in launcher.requests[0].headers, "nothing to be conditional on yet"


def test_the_second_read_is_conditional_and_an_unchanged_document_costs_nothing(monkeypatch):
    launcher = _Launcher(
        httpx.Response(200, json=_document(3, "mood"), headers={"ETag": '"3"'}),
        httpx.Response(304, headers={"ETag": '"3"'}),
    )
    provider = DimensionProvider()
    poller = _poller(provider, launcher, monkeypatch)

    async def twice() -> bool:
        await poller.refresh_once()
        return await poller.refresh_once()

    assert asyncio.run(twice()) is False, "304 applies nothing"
    assert launcher.requests[1].headers["if-none-match"] == '"3"'
    assert sorted(provider.snapshot()) == ["mood"], "and leaves the loaded set alone"


@pytest.mark.parametrize(
    ("response", "why"),
    [
        (httpx.Response(500), "the launcher is failing"),
        (httpx.Response(401), "the token was rotated out from under this instance"),
        (httpx.Response(200, json={"revision": "not a number"}), "a document this version cannot read"),
        (httpx.Response(200, content=b"not json"), "a truncated or garbled body"),
    ],
)
def test_a_bad_answer_keeps_the_dimensions_already_loaded(monkeypatch, response, why):
    """Dropping to no dimensions because a network blipped would silently stop annotating a
    conversation — the failure nobody would notice until the labels were missing."""
    launcher = _Launcher(httpx.Response(200, json=_document(1, "mood"), headers={"ETag": '"1"'}), response)
    provider = DimensionProvider()
    poller = _poller(provider, launcher, monkeypatch)

    async def then_fail() -> bool:
        await poller.refresh_once()
        return await poller.refresh_once()

    assert asyncio.run(then_fail()) is False
    assert sorted(provider.snapshot()) == ["mood"], why


def test_an_unreachable_launcher_is_not_an_exception_here(monkeypatch):
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    provider = DimensionProvider({"topic": Annotator(labels=("a",), classify=lambda t: "a")})
    client = httpx.AsyncClient(transport=httpx.MockTransport(refuse), base_url="http://launcher")
    poller = DimensionPoller(provider, "http://launcher", "token", interval_s=30.0, client=client)

    assert asyncio.run(poller.refresh_once()) is False
    assert sorted(provider.snapshot()) == ["topic"], "the code-declared set is untouched"


def test_a_persistent_failure_is_logged_once_not_once_per_tick(monkeypatch, caplog):
    """A launcher down for an hour is one line and a stale-but-working taxonomy."""
    launcher = _Launcher(*[httpx.Response(503) for _ in range(4)])
    poller = _poller(DimensionProvider(), launcher, monkeypatch)

    async def four_times() -> None:
        for _ in range(4):
            await poller.refresh_once()

    with caplog.at_level("WARNING", logger="annotations"):
        asyncio.run(four_times())

    assert sum("keeping the dimensions already loaded" in record.message for record in caplog.records) == 1
    assert len(launcher.requests) == 4, "but it kept trying"


def test_a_recovery_after_a_failure_applies_the_new_document(monkeypatch):
    launcher = _Launcher(
        httpx.Response(503),
        httpx.Response(200, json=_document(2, "mood", "topic"), headers={"ETag": '"2"'}),
    )
    provider = DimensionProvider()
    poller = _poller(provider, launcher, monkeypatch)

    async def fail_then_recover() -> bool:
        await poller.refresh_once()
        return await poller.refresh_once()

    assert asyncio.run(fail_then_recover()) is True
    assert sorted(provider.snapshot()) == ["mood", "topic"]


def test_a_code_declared_dimension_survives_every_configured_set(monkeypatch):
    """The launcher's record cannot take a name the app declared in code — the property the provider
    guarantees, asserted here over the path the record actually arrives by."""
    declared = Annotator(labels=("code",), classify=lambda t: "code")
    launcher = _Launcher(httpx.Response(200, json=_document(1, "topic"), headers={"ETag": '"1"'}))
    provider = DimensionProvider({"topic": declared})
    poller = _poller(provider, launcher, monkeypatch)

    asyncio.run(poller.refresh_once())

    assert provider.snapshot()["topic"] is declared
