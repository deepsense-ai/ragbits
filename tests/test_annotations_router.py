"""The instance's launcher-only annotation routes: try a draft dimension, and report what is running.

Two things are worth stating about what these cover, because both were the point of adding the
routes at all:

- **Preview must not touch the live taxonomy.** A draft an operator is still typing is not a
  dimension any turn may be classified under, so the provider is asserted unchanged around a preview.
- **Status must report observation, not prediction.** The model client is built on the first
  classification, so a dimension with no API key builds perfectly and is `idle` until something asks
  it. A status route that said "running" there would be asserting the one thing it cannot know.

The signature gate is the same one `tests/test_analytics.py` proves for the analytics routes, and is
re-proved rather than assumed: these routes spend the project's model budget, so "only the launcher,
only for this instance, only with this scope" is the whole of their access control.
"""

from __future__ import annotations

import asyncio
import json
import pathlib

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from launcher_credential import Launcher
from pydantic_ai.models.test import TestModel
from rb2.annotations.llm import AnnotationsDocument, DimensionSpec
from rb2.annotations.router import SCOPE_ANNOTATIONS, build_router
from rb2.annotations.serve import DimensionProvider

#: The document the launcher publishes, read verbatim — the same bytes the Rust side asserts it
#: serialises. A test that built its own would pass while the two sides disagreed, which is exactly
#: how the envelope bug this suite exists beside got shipped.
_CONTRACT = pathlib.Path(__file__).resolve().parents[1] / "contract/agent-image/v1"
EXAMPLE = json.loads((_CONTRACT / "annotations-document.example.json").read_text())
PREVIEW_EXAMPLE = json.loads((_CONTRACT / "annotation-preview.example.json").read_text())
STATUS_EXAMPLE = json.loads((_CONTRACT / "annotation-status.example.json").read_text())


def _spec(**overrides) -> DimensionSpec:
    fields = {
        "name": "mood",
        "labels": ("happy", "upset"),
        "prompt": "pick the mood of the message",
    }
    return DimensionSpec(**{**fields, **overrides})


def _app(provider: DimensionProvider) -> FastAPI:
    """A bare app carrying just this router. No `app.state.extensions`, so the router falls back to
    the hooks it was built over — which is what lets these tests drive it without a whole ragbits app."""
    app = FastAPI()
    app.include_router(build_router(_Hooks(provider)))
    return app


class _Hooks:
    """Only what the router reads off the hooks. The real one carries a turn pipeline this has no
    use for, and building that here would test FastAPI's wiring rather than these handlers."""

    def __init__(self, provider: DimensionProvider) -> None:
        self.provider = provider


@pytest.fixture
def stub_model(monkeypatch):
    """A model that answers without a network or a key, wired the way `build_annotator` reaches it."""
    import pydantic_ai

    real = pydantic_ai.Agent

    def build(_model, **kwargs):
        return real(TestModel(), **kwargs)

    monkeypatch.setattr(pydantic_ai, "Agent", build)


@pytest.fixture
def launcher(monkeypatch) -> Launcher:
    stub = Launcher()
    monkeypatch.setenv("RAGBITS_LAUNCHER_PUBLIC_KEY", stub.public_key)
    monkeypatch.setenv("RAGBITS_INSTANCE_ID", stub.instance)
    return stub


@pytest.fixture
def provider() -> DimensionProvider:
    return DimensionProvider()


@pytest.fixture
def client(provider, launcher) -> TestClient:
    return TestClient(_app(provider), headers=launcher.headers(SCOPE_ANNOTATIONS))


# --- the gate ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [("post", "/api/annotations/preview"), ("get", "/api/annotations/status")],
)
def test_an_unsigned_call_is_refused(provider, launcher, method, path):
    """Neither route is public: a preview costs the project a model call, and a status names the
    prompts' health. Both answer only a launcher that signed for *this* instance."""
    unsigned = TestClient(_app(provider))
    call = getattr(unsigned, method)
    # Refused before the body is looked at, which is why the POST needs none.
    assert call(path).status_code == 401


def test_a_token_for_another_scope_is_refused(provider, launcher):
    """The launcher holds one key for every scope, so the scope is the only thing separating this
    surface from the analytics one. A token minted for that must not open this."""
    wrong = TestClient(_app(provider), headers=launcher.headers("analytics"))
    assert wrong.get("/api/annotations/status").status_code == 401


def test_a_token_for_a_sibling_instance_is_refused(provider, launcher):
    sibling = TestClient(_app(provider), headers=launcher.headers(SCOPE_ANNOTATIONS, aud="travel--green-9"))
    assert sibling.get("/api/annotations/status").status_code == 401


# --- preview ----------------------------------------------------------------------------------


def test_a_preview_classifies_the_sample_and_answers_a_label(client, stub_model):
    response = client.post(
        "/api/annotations/preview",
        json={"dimension": _spec().model_dump(), "text": "the flight was late"},
    )
    # `TestModel` answers with the first value its output type allows, so the answer is deterministic
    # without this asserting on what a real model would pick out of the set.
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["labels"] == ["happy"]
    assert body["duration_ms"] >= 0


def test_a_preview_leaves_the_live_taxonomy_alone(client, stub_model, provider):
    """The property that makes previewing a draft safe: it is not an apply."""
    provider.apply_document(AnnotationsDocument.model_validate(EXAMPLE))
    before = dict(provider.snapshot())
    before_revision = provider.status()["revision"]

    client.post(
        "/api/annotations/preview",
        json={"dimension": _spec(name="draft").model_dump(), "text": "hello"},
    )

    assert dict(provider.snapshot()) == before
    assert provider.status()["revision"] == before_revision
    assert "draft" not in provider.snapshot()


def test_a_draft_that_could_not_be_saved_is_refused_before_a_model_is_called(client, stub_model):
    """The same bounds a save enforces, so a preview never shows an operator a result for a
    dimension they cannot actually have."""
    response = client.post(
        "/api/annotations/preview",
        json={"dimension": {"name": "mood", "labels": ["only-one"], "prompt": "x"}, "text": "hi"},
    )
    assert response.status_code == 422


def test_an_empty_sample_is_refused_rather_than_reported_as_no_call(client, stub_model):
    """ "The classifier made no call" is a real answer about a real sample; for a blank one it would
    be a misleading way to say the operator forgot to type anything."""
    response = client.post(
        "/api/annotations/preview",
        json={"dimension": _spec().model_dump(), "text": "   "},
    )
    assert response.status_code == 422
    assert "sample" in response.json()["detail"]


def test_a_model_that_cannot_be_reached_is_reported_with_its_reason(client, monkeypatch):
    """The failure an operator most needs named: no key, a bad provider prefix, a refusal. It is
    lazy — it happens on the first call, not at build — so only running one surfaces it."""
    import pydantic_ai

    def refuse(_model, **kwargs):
        raise pydantic_ai.exceptions.UserError("Set the OPENAI_API_KEY environment variable")

    monkeypatch.setattr(pydantic_ai, "Agent", refuse)
    response = client.post(
        "/api/annotations/preview",
        json={"dimension": _spec().model_dump(), "text": "the flight was late"},
    )
    # The client could not be built, so the classifier declines rather than raising — the contract's
    # "no call". The operator learns it here instead of from a log a day later.
    assert response.status_code == 200, response.text
    assert response.json()["labels"] == []
    assert response.json()["detail"]


def test_a_model_that_never_answers_is_a_timeout_the_operator_can_act_on(client, monkeypatch):
    """A slow model is the failure a preview exists to find *before* the prompt runs on every turn,
    so it gets its own status and its own advice.

    Pinned on the interpreter as well as the handler: `asyncio.wait_for` raises the builtin
    `TimeoutError` only from Python 3.11: on 3.10, which this package supports, it raises a separate
    `asyncio.TimeoutError` that `except TimeoutError` does not catch. Naming only the builtin sent
    this down the generic 502 branch, where the exception's empty message rendered as
    `"TimeoutError: "` — a refusal with no reason in it.
    """
    import pydantic_ai
    from pydantic_ai.models.function import AgentInfo, FunctionModel

    async def never(messages, info: AgentInfo):
        await asyncio.sleep(10)

    real = pydantic_ai.Agent
    monkeypatch.setattr(pydantic_ai, "Agent", lambda _model, **kw: real(FunctionModel(never), **kw))
    monkeypatch.setenv("RAGBITS_ANNOTATIONS_CLASSIFY_TIMEOUT_S", "1")

    response = client.post(
        "/api/annotations/preview",
        json={"dimension": _spec().model_dump(), "text": "the flight was late"},
    )

    assert response.status_code == 504, response.text
    assert "did not answer in time" in response.json()["detail"]


# --- status -----------------------------------------------------------------------------------


def test_status_reports_the_revision_it_applied(client, stub_model, provider):
    provider.apply_document(AnnotationsDocument.model_validate(EXAMPLE))
    body = client.get("/api/annotations/status").json()
    assert body["revision"] == EXAMPLE["revision"]
    assert body["applied_at"]
    # `topic` is disabled in the example, so it was never asked to run and has no health to report.
    assert [d["name"] for d in body["dimensions"]] == ["mood"]


def test_a_built_dimension_is_idle_until_something_asks_it(client, stub_model, provider):
    """Not "running": the model client is built on the first classification, so at this point
    nothing has established that this instance can classify at all."""
    provider.apply_document(AnnotationsDocument(revision=4, dimensions=(_spec(),)))
    (dimension,) = client.get("/api/annotations/status").json()["dimensions"]
    assert dimension["state"] == "idle"
    assert dimension["last_ok"] is None


@pytest.mark.anyio
async def test_a_dimension_that_has_answered_reads_as_running(client, stub_model, provider):
    provider.apply_document(AnnotationsDocument(revision=4, dimensions=(_spec(),)))
    from rb2.annotations import TurnText

    await provider.snapshot()["mood"].classify(TurnText(user_text="late again", assistant_text=""))

    (dimension,) = client.get("/api/annotations/status").json()["dimensions"]
    assert dimension["state"] == "running"
    assert dimension["last_ok"]


@pytest.mark.anyio
async def test_a_dimension_whose_client_cannot_be_built_reads_as_failing(client, provider, monkeypatch):
    """The case that motivated the whole route: today this dimension looks saved, enabled and
    healthy in the console while classifying nothing, for as long as the key stays missing."""
    import pydantic_ai
    from rb2.annotations import TurnText

    def refuse(_model, **kwargs):
        raise pydantic_ai.exceptions.UserError("Set the OPENAI_API_KEY environment variable")

    monkeypatch.setattr(pydantic_ai, "Agent", refuse)
    provider.apply_document(AnnotationsDocument(revision=4, dimensions=(_spec(),)))
    await provider.snapshot()["mood"].classify(TurnText(user_text="late again", assistant_text=""))

    (dimension,) = client.get("/api/annotations/status").json()["dimensions"]
    assert dimension["state"] == "failing"
    assert "OPENAI_API_KEY" in dimension["detail"]


def test_a_configured_name_the_code_already_owns_reads_as_shadowed(launcher, stub_model):
    """A configured dimension that lost a name clash is ignored however healthy its classifier is,
    so reporting anything else would be the most misleading thing this route could say."""
    from rb2.annotations import Annotator

    declared = {"mood": Annotator(labels=("happy",), classify=lambda _turn: "happy")}
    provider = DimensionProvider(declared)
    signed = TestClient(_app(provider), headers=launcher.headers(SCOPE_ANNOTATIONS))
    provider.apply_document(AnnotationsDocument(revision=4, dimensions=(_spec(),)))
    (dimension,) = signed.get("/api/annotations/status").json()["dimensions"]
    assert dimension["state"] == "shadowed"
    assert "declared in the agent's code" in dimension["detail"]


# --- the published bytes ----------------------------------------------------------------------


def test_the_published_preview_request_is_one_this_route_accepts(client, stub_model):
    """The launcher builds this body and the console types into it; both sides read the same file.

    Pinned because the last time an envelope crossed this boundary unpinned, every test passed on
    both sides while nothing worked in production — each had only ever read what it had written.
    """
    response = client.post("/api/annotations/preview", json=PREVIEW_EXAMPLE["request"])

    assert response.status_code == 200, response.text
    assert sorted(response.json()) == sorted(PREVIEW_EXAMPLE["response"])


def test_the_published_status_shape_is_the_one_this_route_answers(client, stub_model, provider):
    provider.apply_document(AnnotationsDocument.model_validate(EXAMPLE))
    body = client.get("/api/annotations/status").json()

    assert sorted(body) == sorted(STATUS_EXAMPLE)
    assert sorted(body["dimensions"][0]) == sorted(STATUS_EXAMPLE["dimensions"][0])


def test_every_published_state_is_one_the_probe_can_actually_produce():
    """The console styles each state by name, so a state named only in the example — or produced only
    in code — is a badge that renders wrong rather than a test that fails."""
    from rb2.annotations.llm import ClassifierProbe

    probe = ClassifierProbe()
    produced = {probe.state}
    for note, reason in (
        (probe.unbuildable, "no key"),
        (probe.skipped, "bad spec"),
        (probe.unavailable, "no client"),
    ):
        note(reason)
        produced.add(probe.state)
    probe.answered()
    produced.add(probe.state)
    # `shadowed` is the provider's to add, not the probe's: it is a fact about the name, not the
    # classifier, and no probe ever carries it.
    assert produced | {"shadowed"} == {"idle", "running", "failing", "skipped", "unavailable", "shadowed"}
    assert {d["state"] for d in STATUS_EXAMPLE["dimensions"]} <= produced
