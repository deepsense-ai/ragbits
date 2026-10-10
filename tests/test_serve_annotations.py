"""Write-time annotations: labels land in metadata, contracts hold, opt-out is a true no-op.

Runs on the shared embedded database (``db_conn`` fixture). The agent is a stub adapter and the
classifiers are plain callables — no SDK, no network, no API keys.
"""

from __future__ import annotations

import contextlib
import json
import pathlib
import threading
import time

import httpx
import pytest
from ag_ui.core import (
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
)
from fastapi.testclient import TestClient
from rb2.annotations import Annotator, TurnText, single_label
from rb2.annotations.serve import annotations as annotations_extension
from rb2.annotations.serve import extension as discovered_extension
from rb2.core.adapter import AppCut, MemoryStamp
from rb2.history.retention import erase_conversation
from rb2.history.tables import CONVERSATIONS, TURNS
from rb2.serve.app import build_fastapi_app
from rb2.web import WebChannel

#: Stamp for this file's stub adapters — the app records it, nothing asserts on it.
_STUB_STAMP = MemoryStamp(sdk="stub", version="1")


class StubAdapter:
    sdk = "stub"

    def stream(self, ctx):
        return self._gen(ctx)

    async def _gen(self, ctx):
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        yield TextMessageStartEvent(message_id="m1", role="assistant")
        yield TextMessageContentEvent(message_id="m1", delta="the salary range is confidential")
        yield TextMessageEndEvent(message_id="m1")
        ctx.memory_outcome = AppCut(full=json.dumps([{"t": 1}]).encode(), stamp=_STUB_STAMP)
        ctx.usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
        ctx.provider, ctx.model = "stub", "stub-1"
        yield RunFinishedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)


@contextlib.contextmanager
def _client(db_conn, tenant, monkeypatch, annotators):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    # No auth configured for this stub-adapter suite: exercise the pipeline via the explicit dev
    # escape hatch, same as the `client` fixture in test_serve_api.py (the per-user isolation baseline made auth
    # mandatory on /agui, so without this every run here 401s before a turn ever persists).
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    app = build_fastapi_app(
        adapters={"stub": StubAdapter()},
        db=db_conn,
        # Annotation is a serve extension now: the same dimensions ride in
        # through the extension seam instead of a core parameter.
        extensions={"web": WebChannel().extension(), "annotations": annotations_extension(**annotators)}
        if annotators
        else {"web": WebChannel().extension()},
    )
    with TestClient(app) as test_client:
        yield test_client
        # Annotation is a fire-and-forget task that lifespan shutdown deliberately cancels, so
        # leaving this block early would race the classifier against that cancel — the labels
        # these tests assert on would land only sometimes. Drain before shutdown instead of
        # weakening the product's cancel-on-shutdown contract.
        deadline = time.monotonic() + 5
        while app.state.background_tasks and time.monotonic() < deadline:
            time.sleep(0.01)


def _run_payload(thread_id: str, text: str) -> dict:
    return {
        "threadId": thread_id,
        "runId": "run-1",
        "messages": [{"id": "u1", "role": "user", "content": text}],
        "tools": [],
        "context": [],
        "state": None,
        "forwardedProps": {"agent": "stub"},
    }


def _annotations(db_conn, tenant, cid):
    with db_conn.read() as view:
        row = view.get(CONVERSATIONS, (tenant, cid))
    return (((row or {}).get("metadata")) or {}).get("annotations")


def _turn_statuses(db_conn, tenant, cid) -> list[str]:
    with db_conn.read() as view:
        return [row["status"] for _key, row in view.prefix(TURNS, tenant, cid)]


def _topic(text: TurnText) -> str | None:
    # keyed off the user side only — the stub's canned reply always mentions "salary"
    return "compensation" if "salary" in (text.user_text or "") else "other"


@pytest.mark.parametrize("erased", [False, True])
def test_background_labels_after_claim_release_respect_erasure(db_conn, tenant, monkeypatch, erased):
    started, release = threading.Event(), threading.Event()

    def classify(_text):
        started.set()
        if not release.wait(5):
            raise TimeoutError("test did not release classifier")
        return "compensation"

    annotators = {"topic": Annotator(labels=("compensation",), classify=classify)}
    with _client(db_conn, tenant, monkeypatch, annotators) as client:
        try:
            response = client.post("/agui", json=_run_payload("late-labels", "salary"))
            assert response.status_code == 200
            assert started.wait(5)
            if erased:
                erase_conversation(db_conn, tenant, "late-labels")
        finally:
            release.set()

    stored = _annotations(db_conn, tenant, "late-labels")
    if erased:
        assert not stored
    else:
        assert stored["topic"]["main"] == "compensation"


def test_labels_land_in_metadata_with_version_and_turn(db_conn, tenant, monkeypatch):
    seen: list[TurnText] = []

    def spy_topic(text: TurnText) -> str | None:
        seen.append(text)
        return _topic(text)

    annotators = {"topic": Annotator(labels=("compensation", "other"), classify=spy_topic, version="v1")}
    with _client(db_conn, tenant, monkeypatch, annotators) as client:
        client.post("/agui", json=_run_payload("c1", "what is the salary of X?"))

    assert _annotations(db_conn, tenant, "c1") == {
        "topic": {
            "main": "compensation",
            "additional": [],
            "seen": ["compensation"],
            "version": "v1",
            "turn_index": 0,
        }
    }
    # the classifier saw both sides of the turn, transiently, plus the whole-conversation transcript
    assert seen[0].user_text == "what is the salary of X?"
    assert "confidential" in seen[0].assistant_text
    assert seen[0].conversation == "what is the salary of X?"


def test_labels_are_sticky_latest_updates_but_seen_accumulates(db_conn, tenant, monkeypatch):
    """Policy labels must not be forgettable: a conversation that touched a sensitive topic once
    stays flagged in ``seen`` even when later turns move on (``label`` tracks the latest)."""
    annotators = {
        "topic": Annotator(labels=("compensation", "other"), classify=_topic),
        "lang": Annotator(labels=("en", "pl"), classify=lambda t: "en"),
    }
    with _client(db_conn, tenant, monkeypatch, annotators) as client:
        client.post("/agui", json=_run_payload("c1", "what is the salary of X?"))
        client.post("/agui", json=_run_payload("c1", "and the weather?"))

    stored = _annotations(db_conn, tenant, "c1")
    assert stored["topic"]["main"] == "other"  # the latest classification
    assert stored["topic"]["additional"] == []
    assert stored["topic"]["seen"] == ["compensation", "other"]  # the sensitive touch survives
    assert stored["topic"]["turn_index"] == 1
    assert stored["lang"] == {"main": "en", "additional": [], "seen": ["en"], "version": "1", "turn_index": 1}


def test_out_of_set_label_is_dropped(db_conn, tenant, monkeypatch):
    """The privacy contract: only values from the declared closed set may be stored."""
    leaky = Annotator(labels=("a", "b"), classify=lambda t: f"user said: {t.user_text}")
    with _client(db_conn, tenant, monkeypatch, {"topic": leaky}) as client:
        response = client.post("/agui", json=_run_payload("c1", "secret content"))

    assert response.status_code == 200
    assert _annotations(db_conn, tenant, "c1") is None  # nothing stored, turn unaffected


def test_broken_classifier_never_fails_the_turn(db_conn, tenant, monkeypatch):
    def boom(text: TurnText) -> str:
        raise RuntimeError("classifier down")

    annotators = {
        "topic": Annotator(labels=("a",), classify=boom),
        "lang": Annotator(labels=("en",), classify=lambda t: "en"),
    }
    with _client(db_conn, tenant, monkeypatch, annotators) as client:
        response = client.post("/agui", json=_run_payload("c1", "hi"))

    assert response.status_code == 200
    assert _turn_statuses(db_conn, tenant, "c1") == ["ok"]  # the turn persisted normally
    assert _annotations(db_conn, tenant, "c1") == {
        "lang": {"main": "en", "additional": [], "seen": ["en"], "version": "1", "turn_index": 0}
    }


def test_deferred_annotator_is_skipped_until_batch_engine_exists(db_conn, tenant, monkeypatch):
    """mode="deferred" declares intent for the future batch engine — it must not run inline
    (that would grant a freshness the consumer opted out of) and must not error."""
    annotators = {
        "topic": Annotator(labels=("compensation", "other"), classify=_topic, mode="deferred"),
        "lang": Annotator(labels=("en",), classify=lambda t: "en"),  # inline default
    }
    with _client(db_conn, tenant, monkeypatch, annotators) as client:
        response = client.post("/agui", json=_run_payload("c1", "what is the salary of X?"))

    assert response.status_code == 200
    stored = _annotations(db_conn, tenant, "c1")
    assert "topic" not in stored  # deferred: skipped, not classified inline
    assert stored["lang"]["main"] == "en"


def test_unknown_annotator_mode_is_rejected_at_declaration():
    with pytest.raises(ValueError, match="inline.*deferred"):
        Annotator(labels=("a",), classify=lambda t: "a", mode="nightly")


@pytest.mark.parametrize("annotators", [None, {}])
def test_no_annotators_is_a_true_no_op(db_conn, tenant, monkeypatch, annotators):
    with _client(db_conn, tenant, monkeypatch, annotators) as client:
        client.post("/agui", json=_run_payload("c1", "hi"))
    with db_conn.read() as view:
        assert view.get(CONVERSATIONS, (tenant, "c1"))["metadata"] is None  # untouched, exactly as before the feature


def test_multi_label_stores_main_additional_and_union(db_conn, tenant, monkeypatch):
    """A dimension may assign several labels: `main` is the primary, `additional` holds the rest,
    out-of-set members are dropped, and `seen` unions across turns."""
    annotators = {
        "topic": Annotator(
            labels=("a", "b", "c"),
            classify=lambda t: ["b", "a", "zzz"] if "multi" in (t.user_text or "") else ["c"],
            version="v2",
        )
    }
    with _client(db_conn, tenant, monkeypatch, annotators) as client:
        client.post("/agui", json=_run_payload("c1", "multi please"))

    stored = _annotations(db_conn, tenant, "c1")["topic"]
    assert stored["main"] == "b"  # primary = first returned
    assert stored["additional"] == ["a"]  # the rest, in order ("zzz" dropped as out-of-set)
    assert stored["seen"] == ["a", "b"]


def test_single_label_render_stores_main_without_additional(db_conn, tenant, monkeypatch):
    """`render=single_label` owns the payload shape: just `main`, no always-empty `additional`.
    The framework still stamps `seen`/`version`/`turn_index` on top."""
    annotators = {
        "sensitive": Annotator(
            labels=("sensitive", "other"),
            classify=lambda t: "sensitive" if "salary" in (t.user_text or "") else "other",
            render=single_label,
            version="v1",
        )
    }
    with _client(db_conn, tenant, monkeypatch, annotators) as client:
        client.post("/agui", json=_run_payload("c1", "what is the salary of X?"))

    assert _annotations(db_conn, tenant, "c1") == {
        "sensitive": {"main": "sensitive", "seen": ["sensitive"], "version": "v1", "turn_index": 0}
    }


def test_broken_render_never_fails_the_turn(db_conn, tenant, monkeypatch):
    """`render` is consumer code: a render that raises skips just that dimension (logged), the
    turn persists normally and a sibling annotator still applies — same contract as classify."""

    def boom(labels: list[str]) -> dict:
        raise RuntimeError("render down")

    annotators = {
        "topic": Annotator(labels=("a",), classify=lambda t: "a", render=boom),
        "lang": Annotator(labels=("en",), classify=lambda t: "en"),
    }
    with _client(db_conn, tenant, monkeypatch, annotators) as client:
        response = client.post("/agui", json=_run_payload("c1", "hi"))

    assert response.status_code == 200
    assert _turn_statuses(db_conn, tenant, "c1") == ["ok"]  # the turn persisted normally
    assert _annotations(db_conn, tenant, "c1") == {
        "lang": {"main": "en", "additional": [], "seen": ["en"], "version": "1", "turn_index": 0}
    }


def test_annotators_see_whole_conversation_transcript(db_conn, tenant, monkeypatch):
    seen: list[TurnText] = []

    def spy(text: TurnText) -> str:
        seen.append(text)
        return "a"

    annotators = {"topic": Annotator(labels=("a",), classify=spy)}
    with _client(db_conn, tenant, monkeypatch, annotators) as client:
        client.post("/agui", json=_run_payload("c1", "first message"))
        client.post("/agui", json=_run_payload("c1", "second message"))

    # the second turn's classifier saw BOTH user messages, not just the latest
    assert seen[0].conversation == "first message"
    assert seen[1].conversation == "first message\nsecond message"


def test_get_annotations_reads_back_stored_labels(db_conn, tenant, monkeypatch):
    from rb2.core.store import AguiStore

    annotators = {"topic": Annotator(labels=("compensation", "other"), classify=_topic)}
    with _client(db_conn, tenant, monkeypatch, annotators) as client:
        client.post("/agui", json=_run_payload("c1", "what is the salary of X?"))

    read = AguiStore(db_conn).get_annotations(tenant, "c1")
    assert read["topic"]["main"] == "compensation"
    assert AguiStore(db_conn).get_annotations(tenant, "does-not-exist") is None


def test_before_annotator_labels_stored_on_turn_one(db_conn, tenant, monkeypatch):
    """A `before` annotator classifies pre-response; the conversations row is created lazily, so its
    label is held on the turn context and merged at post-commit — and thus lands even on turn 1."""
    annotators = {"topic": Annotator(labels=("compensation", "other"), classify=_topic, phase="before", version="v1")}
    with _client(db_conn, tenant, monkeypatch, annotators) as client:
        response = client.post("/agui", json=_run_payload("c1", "what is the salary of X?"))

    assert response.status_code == 200
    assert _annotations(db_conn, tenant, "c1") == {
        "topic": {
            "main": "compensation",
            "additional": [],
            "seen": ["compensation"],
            "version": "v1",
            "turn_index": 0,
        }
    }


def test_before_annotator_best_effort(db_conn, tenant, monkeypatch):
    """A `before` annotator that raises never breaks or fails the turn; a sibling `before` still applies."""

    def boom(text: TurnText) -> str:
        raise RuntimeError("before down")

    annotators = {
        "topic": Annotator(labels=("a",), classify=boom, phase="before"),
        "lang": Annotator(labels=("en",), classify=lambda t: "en", phase="before"),
    }
    with _client(db_conn, tenant, monkeypatch, annotators) as client:
        response = client.post("/agui", json=_run_payload("c1", "hi"))

    assert response.status_code == 200
    assert _turn_statuses(db_conn, tenant, "c1") == ["ok"]  # the turn persisted normally
    assert _annotations(db_conn, tenant, "c1") == {
        "lang": {"main": "en", "additional": [], "seen": ["en"], "version": "1", "turn_index": 0}
    }


async def test_before_labels_ride_the_turn_capability():
    """The extension's capability provider turns a turn's held ``before`` results into one
    content-free ``annotations.before`` block — labels only, never the payload — and
    ``before_labels()`` is how agent code reads it off the ambient set (ADR 0038). No DB."""
    from ag_ui.core import RunAgentInput
    from rb2.annotations import AppliedAnnotation
    from rb2.annotations.serve import EXTENSION_ID, _AnnotationsCapability, before_labels
    from rb2.core.adapter import TurnContext
    from rb2.core.capability import reset_turn_capabilities, set_turn_capabilities

    run_input = RunAgentInput(
        thread_id="t", run_id="r", messages=[], tools=[], context=[], state=None, forwarded_props=None
    )
    ctx = TurnContext(tenant_id="t", conversation_id="c", run_input=run_input)
    ctx.extras[EXTENSION_ID] = {
        "before": {
            "topic": AppliedAnnotation(labels=["b", "a"], payload={"main": "b", "additional": ["a"]}, version="v1"),
            "sensitive": AppliedAnnotation(labels=["sensitive"], payload={"main": "sensitive"}, version="v1"),
        }
    }
    capability = await _AnnotationsCapability().for_turn(ctx, None)
    block = capability.block("annotations.before")
    assert block is not None and block.placement == "turn"
    assert block.data == {"topic": ["b", "a"], "sensitive": ["sensitive"]}
    assert "payload" not in block.text() and "sensitive: sensitive" in block.text()

    assert before_labels() == {}  # outside a served turn
    token = set_turn_capabilities(capability)
    try:
        assert before_labels() == {"topic": ["b", "a"], "sensitive": ["sensitive"]}
    finally:
        reset_turn_capabilities(token)


# --- installed-is-on, and the dimension set as a per-turn snapshot -------------------------------


def test_extension_owns_its_id_and_core_names_the_same_slot():
    """The extension names itself and core names the slot it reads (ADR 0020). Two literals, pinned
    equal here — this test is what the old ``EXTENSION_ID = ANNOTATIONS_EXTRA_KEY`` binding bought,
    without core owning an extension's identity."""
    from rb2.annotations.serve import EXTENSION_ID
    from rb2.core.epilogue import ANNOTATIONS_EXTRA_KEY

    assert EXTENSION_ID == ANNOTATIONS_EXTRA_KEY


def test_discovered_with_nothing_declared_is_a_true_no_op(db_conn, tenant, monkeypatch):
    """Installed means on, but a dimension-less extension costs a turn nothing: no classifier, no
    metadata, the persist path unchanged. Passed explicitly here — ``_client`` leaves the extension
    out entirely when ``annotators`` is falsy, which would prove the *absent* case, not this one."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    ext = discovered_extension()
    app = build_fastapi_app(
        adapters={"stub": StubAdapter()},
        db=db_conn,
        extensions={"web": WebChannel().extension(), "annotations": ext},
    )
    with TestClient(app) as client:
        client.post("/agui", json=_run_payload("c-inert", "hi"))
    with db_conn.read() as view:
        assert view.get(CONVERSATIONS, (tenant, "c-inert"))["metadata"] is None
    assert ext.config() == {"declared": []}


def test_config_publishes_declared_dimensions_without_prompts():
    """``/api/config`` is public and frozen at build, so it carries what a console shows as
    "declared in code" — names, phases, labels — and nothing about how they classify."""
    ext = annotations_extension(
        topic=Annotator(labels=("a", "b"), classify=lambda t: "a"),
        sensitive=Annotator(labels=("yes", "no"), classify=lambda t: "no", phase="before", render=single_label),
    )
    assert ext.config() == {
        "declared": [
            {"name": "sensitive", "phase": "before", "labels": ["yes", "no"]},
            {"name": "topic", "phase": "after", "labels": ["a", "b"]},
        ]
    }


def test_a_turn_keeps_the_dimension_set_it_started_with(db_conn, tenant, monkeypatch):
    """One turn, one taxonomy: a configured set replaced between ``before_turn`` and the after phase
    must not change what this turn stores, or a turn would be classified half under each."""
    late = Annotator(labels=("late",), classify=lambda t: "late")
    ext = discovered_extension()
    provider = ext.hooks.provider
    provider.apply({"early": Annotator(labels=("early",), classify=lambda t: "early")})

    class SwapMidTurn(StubAdapter):
        def stream(self, ctx):
            provider.apply({"late": late})  # lands after before_turn snapshotted, before after_commit
            return self._gen(ctx)

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    app = build_fastapi_app(
        adapters={"stub": SwapMidTurn()}, db=db_conn, extensions={"web": WebChannel().extension(), "annotations": ext}
    )
    with TestClient(app) as client:
        client.post("/agui", json=_run_payload("c-swap", "hi"))
        deadline = time.monotonic() + 5
        while app.state.background_tasks and time.monotonic() < deadline:
            time.sleep(0.01)

    stored = _annotations(db_conn, tenant, "c-swap")
    assert set(stored) == {"early"}, "the swapped-in dimension must wait for the next turn"


def test_code_declared_dimensions_win_a_name_clash(caplog):
    """A configured dimension may not take a name the app declared in code: agent code reads that
    name's labels through ``before_labels()``, so shadowing it would change behaviour the code
    cannot see. Logged once, not once per turn."""
    from rb2.annotations.serve import DimensionProvider

    declared = Annotator(labels=("code",), classify=lambda t: "code")
    configured = Annotator(labels=("console",), classify=lambda t: "console")
    provider = DimensionProvider({"topic": declared})

    with caplog.at_level("WARNING", logger="annotations"):
        provider.apply({"topic": configured, "mood": configured})
        provider.apply({"topic": configured})

    snapshot = provider.snapshot()
    assert snapshot["topic"] is declared
    assert set(snapshot) == {"topic"}, "apply replaces the configured set wholesale"
    assert sum("declared in this app's code" in record.message for record in caplog.records) == 1


def test_the_snapshot_cannot_be_mutated_through():
    """The snapshot is read-only so a hook cannot edit what another turn classifies with."""
    from rb2.annotations.serve import DimensionProvider

    provider = DimensionProvider({"topic": Annotator(labels=("a",), classify=lambda t: "a")})
    extra = Annotator(labels=("b",), classify=lambda t: "b")
    with pytest.raises(TypeError):
        provider.snapshot()["mood"] = extra  # ty: ignore[unsupported-operation]


# --- the poller, wired through the lifespan -----------------------------------------------------


def _launcher_serving(document: dict) -> httpx.MockTransport:
    """A launcher that answers the poller with one document, revision as ETag, 304 thereafter."""
    etag = f'"{document["revision"]}"'

    def handle(request: httpx.Request) -> httpx.Response:
        if request.headers.get("if-none-match") == etag:
            return httpx.Response(304, headers={"ETag": etag})
        return httpx.Response(200, json=document, headers={"ETag": etag})

    return httpx.MockTransport(handle)


@contextlib.contextmanager
def _supervised_client(db_conn, tenant, monkeypatch, document: dict, *, epilogue=None):
    """An app started the way a launcher starts one — the env pair set — with the poller's HTTP
    swapped for a transport serving ``document``. Yields the client and the extension, so a test
    can watch the provider fill and the poll task stop."""
    import pydantic_ai
    from pydantic_ai.models.test import TestModel
    from rb2.annotations.poller import DimensionPoller

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("RAGBITS_LAUNCHER_URL", "http://launcher")
    monkeypatch.setenv("RAGBITS_PROJECT_TOKEN", "project-token")
    monkeypatch.setenv("RAGBITS_ANNOTATIONS_REFRESH_S", "1")
    # Configured dimensions build a real pydantic-ai Agent on first use; inject a model so no key
    # is ever asked for and the classification is deterministic (TestModel picks the first label).
    real_agent = pydantic_ai.Agent
    monkeypatch.setattr(pydantic_ai, "Agent", lambda _m, **kw: real_agent(TestModel(), **kw))

    transport = _launcher_serving(document)
    original_init = DimensionPoller.__init__

    def with_fake_transport(self, provider, url, token, *, interval_s, client=None):
        original_init(
            self,
            provider,
            url,
            token,
            interval_s=interval_s,
            client=httpx.AsyncClient(transport=transport, base_url=url),
        )

    monkeypatch.setattr(DimensionPoller, "__init__", with_fake_transport)

    ext = discovered_extension()
    app = build_fastapi_app(
        adapters={"stub": StubAdapter()},
        db=db_conn,
        extensions={"web": WebChannel().extension(), "annotations": ext},
        epilogue=epilogue,
    )
    with TestClient(app) as test_client:
        # The poll task is the one thing in `background_tasks` at this point: the lifespan created
        # it and no turn has run. Held so the drain below can leave it out — it never finishes on
        # its own, and the lifespan's exit is what stops it — and so a test can assert that.
        (poll_task,) = app.state.background_tasks
        yield test_client, ext, app, poll_task
        deadline = time.monotonic() + 5
        while (app.state.background_tasks - {poll_task}) and time.monotonic() < deadline:
            time.sleep(0.01)


def _wait_for(predicate, *, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        time.sleep(0.02)


def test_a_launcher_supervised_instance_pulls_its_dimensions_and_a_turn_carries_them(db_conn, tenant, monkeypatch):
    """End to end through the lifespan: the env pair starts the poller, the launcher's own example
    document is applied, an enabled dimension labels the next turn, a disabled one does not — and
    the poll task is stopped by the lifespan on the way out rather than left to shutdown's grace."""
    example = json.loads(
        (
            pathlib.Path(__file__).resolve().parents[1] / "contract/agent-image/v1/annotations-document.example.json"
        ).read_text()
    )
    with _supervised_client(db_conn, tenant, monkeypatch, example) as (client, ext, _app, poll_task):
        provider = ext.hooks.provider
        _wait_for(lambda: set(provider.snapshot()) == {"mood"})

        client.post("/agui", json=_run_payload("c-pulled", "how are things"))

        _wait_for(lambda: (_annotations(db_conn, tenant, "c-pulled") or {}).get("mood") is not None)
        stored = _annotations(db_conn, tenant, "c-pulled")
        assert stored["mood"]["main"] == "happy", "TestModel picks the first label of the closed set"
        assert stored["mood"]["version"] == "2", "the version the launcher stamped, not one invented here"
        assert "topic" not in stored, "enabled: false in the example"

    assert poll_task.cancelled(), "the lifespan stops the poller; it does not wait for shutdown's grace"


def test_the_classify_inline_hint_follows_the_dimension_set_not_a_flag(db_conn, tenant, monkeypatch, caplog):
    """A deployment whose first dimension arrives after boot deserves the hint too. The hint is
    keyed to the dimension set: once for the set the document brought, not again for the same set."""
    from rb2.core.epilogue import Epilogue

    def silent(_e: Epilogue):
        return []

    example = json.loads(
        (
            pathlib.Path(__file__).resolve().parents[1] / "contract/agent-image/v1/annotations-document.example.json"
        ).read_text()
    )
    with caplog.at_level("WARNING", logger="annotations"):
        with _supervised_client(db_conn, tenant, monkeypatch, example, epilogue=[silent]) as (client, ext, _app, _poll):
            _wait_for(lambda: set(ext.hooks.provider.snapshot()) == {"mood"})
            client.post("/agui", json=_run_payload("c-hint-1", "one"))
            client.post("/agui", json=_run_payload("c-hint-2", "two"))
            _wait_for(lambda: _annotations(db_conn, tenant, "c-hint-2") is not None)

    hints = [r for r in caplog.records if "classify_inline is off" in r.message]
    assert len(hints) == 1, "once for this dimension set, not once per turn"
