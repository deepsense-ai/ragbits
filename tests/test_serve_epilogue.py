"""Turn epilogue + async/cancellable classification.

Covers the seam added on top of write-time annotations (ADR 0018):

* an ``Annotator.classify`` may be **async** (awaited on the loop) or a **sync callable that returns
  a coroutine** (awaited via the ``isawaitable`` fallback) — both land labels;
* a registered **epilogue** appends events to the turn's SSE stream after the reply
  (``annotations_card`` → a ``ragbits.annotations`` CUSTOM frame; arbitrary producers too), and a
  producer that raises is dropped best-effort;
* an **errored** turn skips after-phase classification and emits no card, but still persists its
  already-computed ``before``-phase labels (ADR 0018);
* a client disconnect **during the inline classify** no longer cancels it: the commit finishes and
  the labels are stored (ADR 0164).

Runs on the shared embedded database (``db_conn`` fixture). The agent is a stub adapter and the
classifiers are plain callables — no SDK, no network, no API keys.
"""

from __future__ import annotations

import asyncio
import json
import logging

from ag_ui.core import (
    BaseEvent,
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
)
from fastapi.testclient import TestClient
from rb2 import Epilogue, annotations_card, text_message
from rb2.annotations import Annotator, TurnText, normalize_stored_annotations, single_label
from rb2.annotations.serve import annotations as annotations_extension
from rb2.core.adapter import AppCut, MemoryStamp
from rb2.history.tables import CONVERSATIONS, TURNS
from rb2.serve.app import build_fastapi_app
from rb2.web import WebChannel

#: Stamp for this file's stub adapters — the app records it, nothing asserts on it.
_STUB_STAMP = MemoryStamp(sdk="stub", version="1")

ANNOTATIONS_EVENT = "ragbits.annotations"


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


class ErrorAdapter:
    """Raises mid-stream, so the turn is recorded with ``status='error'``."""

    sdk = "stub"

    def stream(self, ctx):
        return self._gen(ctx)

    async def _gen(self, ctx):
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        yield TextMessageStartEvent(message_id="m1", role="assistant")
        yield TextMessageContentEvent(message_id="m1", delta="partial")
        raise RuntimeError("stub exploded")


def _client(
    db_conn, tenant, monkeypatch, annotators=None, epilogue=None, adapter=None, classify_inline=False, budget_s=15.0
):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    # These tests exercise epilogue/annotation behavior, not auth: without this the /agui and history
    # endpoints 401 whenever no Google credentials are configured (e.g. CI has no .env). See the
    # startup warning in app.py.
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    return TestClient(
        build_fastapi_app(
            adapters={"stub": adapter or StubAdapter()},
            db=db_conn,
            # Annotation is a serve extension now; the epilogue stays core.
            extensions={"web": WebChannel().extension(), "annotations": annotations_extension(**annotators)}
            if annotators
            else {"web": WebChannel().extension()},
            epilogue=epilogue,
            classify_inline=classify_inline,
            epilogue_budget_s=budget_s,
        )
    )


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


def _sse_events(text: str) -> list[dict]:
    return [json.loads(line[len("data: ") :]) for line in text.splitlines() if line.startswith("data: ")]


def _cards(events: list[dict]) -> list[dict]:
    return [e for e in events if e.get("type") == "CUSTOM" and e.get("name") == ANNOTATIONS_EVENT]


# --- async / coroutine classifiers -----------------------------------------------------------------


def test_async_classifier_labels_land_in_metadata(db_conn, tenant, monkeypatch):
    """An ``async def`` classify is awaited on the loop (the cancellable path); its label persists."""

    async def classify(text: TurnText) -> str:
        return "compensation" if "salary" in (text.user_text or "") else "other"

    annotators = {"topic": Annotator(labels=("compensation", "other"), classify=classify, version="v1")}
    with _client(db_conn, tenant, monkeypatch, annotators) as client:
        client.post("/agui", json=_run_payload("c1", "what is the salary of X?"))

    assert _annotations(db_conn, tenant, "c1")["topic"]["main"] == "compensation"


def test_sync_callable_returning_coroutine_is_awaited(db_conn, tenant, monkeypatch):
    """A sync callable that *returns* a coroutine (e.g. ``lambda t: aclassify(t)``) is run off-loop,
    then its coroutine is awaited via the ``isawaitable`` fallback — the label still lands."""

    async def aclassify(text: TurnText) -> str:
        return "compensation" if "salary" in (text.user_text or "") else "other"

    annotators = {"topic": Annotator(labels=("compensation", "other"), classify=lambda t: aclassify(t), version="v1")}
    with _client(db_conn, tenant, monkeypatch, annotators) as client:
        client.post("/agui", json=_run_payload("c1", "what is the salary of X?"))

    assert _annotations(db_conn, tenant, "c1")["topic"]["main"] == "compensation"


# --- epilogue emit ---------------------------------------------------------------------------------


def test_epilogue_emits_annotations_card_after_the_reply(db_conn, tenant, monkeypatch):
    """With an epilogue registered, the after-phase result is emitted as a ``ragbits.annotations``
    CUSTOM frame appended to the stream *after* the reply — and the label is still stored (one
    classification feeds both)."""
    annotators = {"topic": Annotator(labels=("compensation", "other"), classify=lambda t: "compensation", version="v1")}
    with _client(db_conn, tenant, monkeypatch, annotators, epilogue=[annotations_card], classify_inline=True) as client:
        response = client.post("/agui", json=_run_payload("c1", "what is the salary of X?"))

    events = _sse_events(response.text)
    types = [e["type"] for e in events]
    cards = _cards(events)
    assert len(cards) == 1
    assert cards[0]["value"] == {"annotations": {"topic": ["compensation"]}}
    # appended *after* the assistant reply, before the stream closes
    assert types.index("CUSTOM") > types.index("TEXT_MESSAGE_END")
    # still persisted — the card reuses the stored after-phase result, no double classification
    assert _annotations(db_conn, tenant, "c1")["topic"]["main"] == "compensation"


def test_arbitrary_producer_events_are_appended_and_a_broken_one_is_dropped(db_conn, tenant, monkeypatch):
    """A producer may emit any events; one that raises is logged and skipped, and later producers
    (and the committed turn) are unaffected."""

    async def boom(epilogue: Epilogue) -> list[BaseEvent]:
        raise RuntimeError("producer down")

    async def note(epilogue: Epilogue) -> list[BaseEvent]:
        return text_message("a follow-up note")

    annotators = {"topic": Annotator(labels=("compensation", "other"), classify=lambda t: "compensation", version="v1")}
    with _client(
        db_conn, tenant, monkeypatch, annotators, epilogue=[boom, note, annotations_card], classify_inline=True
    ) as client:
        response = client.post("/agui", json=_run_payload("c1", "what is the salary of X?"))

    assert response.status_code == 200
    events = _sse_events(response.text)
    # boom raised and was dropped, yet `note` and the card both still emitted after the reply
    assert any("a follow-up note" in (e.get("delta") or "") for e in events)
    assert len(_cards(events)) == 1
    # the turn committed normally despite the broken producer
    assert _annotations(db_conn, tenant, "c1")["topic"]["main"] == "compensation"


def test_epilogue_emits_no_card_when_no_labels(db_conn, tenant, monkeypatch):
    """``annotations_card`` emits nothing when the turn produced no labels."""
    annotators = {"topic": Annotator(labels=("compensation",), classify=lambda t: None, version="v1")}
    with _client(db_conn, tenant, monkeypatch, annotators, epilogue=[annotations_card], classify_inline=True) as client:
        response = client.post("/agui", json=_run_payload("c1", "hello"))

    assert _cards(_sse_events(response.text)) == []


# --- errored turn (documented skip, ADR 0018) --------------------------------------------------


def test_errored_turn_skips_after_phase_and_emits_no_card(db_conn, tenant, monkeypatch):
    """A failed reply is not classified by the after phase and gets no epilogue card. With only an
    ``after``-phase annotator there are no pre-response labels, so nothing is stored."""
    annotators = {"topic": Annotator(labels=("compensation", "other"), classify=lambda t: "compensation", version="v1")}
    with _client(
        db_conn,
        tenant,
        monkeypatch,
        annotators,
        epilogue=[annotations_card],
        adapter=ErrorAdapter(),
        classify_inline=True,
    ) as client:
        response = client.post("/agui", json=_run_payload("c1", "what is the salary of X?"))

    events = _sse_events(response.text)
    assert any(e["type"] == "RUN_ERROR" for e in events)  # the turn did error
    assert _cards(events) == []  # epilogue skipped
    assert _annotations(db_conn, tenant, "c1") is None  # after-phase classification skipped too


def test_errored_turn_still_stores_before_phase_labels(db_conn, tenant, monkeypatch):
    """An errored turn keeps its ``before``-phase labels — they were classified pre-response and
    describe the user's message (a `sensitive` policy flag must survive a failed reply) — while still
    skipping the after phase and emitting no card (ADR 0018)."""
    annotators = {
        "sensitive": Annotator(
            labels=("sensitive", "other"),
            classify=lambda t: "sensitive" if "salary" in (t.user_text or "") else "other",
            render=single_label,
            phase="before",
            version="v1",
        )
    }
    with _client(
        db_conn,
        tenant,
        monkeypatch,
        annotators,
        epilogue=[annotations_card],
        adapter=ErrorAdapter(),
        classify_inline=True,
    ) as client:
        response = client.post("/agui", json=_run_payload("c1", "what is the salary of X?"))

    events = _sse_events(response.text)
    assert any(e["type"] == "RUN_ERROR" for e in events)  # the turn did error
    assert _cards(events) == []  # no card on an errored turn
    stored = _annotations(db_conn, tenant, "c1")  # but the before-phase label is persisted
    assert stored is not None and stored["sensitive"]["main"] == "sensitive"


# --- cancellation of the inline classify (ASGI-level disconnect) -----------------------------------


def _agui_scope() -> dict:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "path": "/agui",
        "raw_path": b"/agui",
        "query_string": b"",
        "scheme": "http",
        "server": ("test", 80),
        "client": ("test", 12345),
        "headers": [(b"content-type", b"application/json"), (b"host", b"test")],
    }


async def _post_agui_disconnect_when(app, payload: dict, ready: asyncio.Event, *, deadline: float = 5.0):
    """Drive one POST /agui through the raw ASGI interface, then disconnect once ``ready`` is set.

    ``ready`` is signalled by the classifier the moment it starts — which is only reached *after* the
    turn has committed (persist runs first), so the producer is parked in the inline classify when we
    disconnect. That makes the cancel land on the classify ``await``, not the shielded persist.
    """
    body = json.dumps(payload).encode()
    scope = _agui_scope()
    disconnect = asyncio.Event()
    body_read = False

    async def receive():
        nonlocal body_read
        if not body_read:
            body_read = True
            return {"type": "http.request", "body": body, "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        return None  # the client accepts frames but we assert via the DB, not the body

    task = asyncio.ensure_future(app(scope, receive, send))
    await asyncio.wait_for(ready.wait(), timeout=deadline)  # classify entered ⇒ persist already done
    disconnect.set()
    await asyncio.wait_for(task, timeout=deadline)


async def test_disconnect_during_inline_classify_lets_it_finish_and_store(db_conn, tenant, monkeypatch):
    """A client disconnect once the reply is delivered no longer cancels the after-commit work
    (ADR 0164): the inline classify the disconnect lands on runs to completion and its labels are
    stored — the commit finishes whether anyone is listening or not."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")

    started = asyncio.Event()
    proceed = asyncio.Event()
    saw_cancel = asyncio.Event()

    async def classify(text: TurnText) -> str:
        started.set()
        try:
            await proceed.wait()
        except asyncio.CancelledError:
            saw_cancel.set()
            raise
        return "compensation"

    annotators = {"topic": Annotator(labels=("compensation", "other"), classify=classify, version="v1")}
    app = build_fastapi_app(
        adapters={"stub": StubAdapter()},
        db=db_conn,
        extensions={"web": WebChannel().extension(), "annotations": annotations_extension(**annotators)},
        epilogue=[annotations_card],
        classify_inline=True,
    )

    async with app.router.lifespan_context(app):
        await _post_agui_disconnect_when(app, _run_payload("c1", "what is the salary of X?"), started)
        proceed.set()  # the classify outlives its stream
        for _ in range(100):
            if _annotations(db_conn, tenant, "c1"):
                break
            await asyncio.sleep(0.02)

    assert not saw_cancel.is_set()
    assert _annotations(db_conn, tenant, "c1")["topic"]["main"] == "compensation"


# --- classify_inline decoupling (ADR 0018) ------------------------------


def test_epilogue_without_classify_inline_keeps_background_and_empty_labels(db_conn, tenant, monkeypatch):
    """Default (`classify_inline=False`): registering a follow-up does NOT move annotation inline.
    The producer sees `annotations={}`, and the label is still stored by the background task."""
    seen: list[dict] = []

    async def spy(epilogue: Epilogue) -> list:
        seen.append(dict(epilogue.annotations))
        return []

    annotators = {"topic": Annotator(labels=("compensation", "other"), classify=lambda t: "compensation", version="v1")}
    with _client(db_conn, tenant, monkeypatch, annotators, epilogue=[spy]) as client:  # classify_inline defaults False
        client.post("/agui", json=_run_payload("c1", "what is the salary of X?"))

    assert seen == [{}]  # producer ran with no labels (inline off)
    # the background task still stored them (drained on the lifespan shutdown grace)
    assert _annotations(db_conn, tenant, "c1")["topic"]["main"] == "compensation"


def test_forgot_classify_inline_warns_once(db_conn, tenant, monkeypatch, caplog):
    """The footgun guard: producers run without labels while annotators are configured but inline is
    off — the server nudges at most once per app."""

    async def noop(epilogue: Epilogue) -> list:
        return []

    annotators = {"topic": Annotator(labels=("compensation", "other"), classify=lambda t: "compensation", version="v1")}
    with _client(db_conn, tenant, monkeypatch, annotators, epilogue=[noop]) as client:
        with caplog.at_level(logging.WARNING, logger="annotations"):
            client.post("/agui", json=_run_payload("c1", "first"))
            client.post("/agui", json=_run_payload("c1", "second"))

    hints = [r for r in caplog.records if "classify_inline" in r.getMessage()]
    assert len(hints) == 1  # once per app, not once per turn


# --- per-turn budget (ADR 0018) -----------------------------------------


def test_epilogue_budget_drops_a_slow_producer_and_closes_the_stream(db_conn, tenant, monkeypatch, caplog):
    """A producer that outlasts `budget_s` is cut off: its events never ship, the stream still closes,
    the turn stays a normal committed turn, and the budget breach is logged."""

    async def slow(epilogue: Epilogue) -> list:
        await asyncio.sleep(5)  # far past the tiny budget below
        return text_message("late follow-up")

    with _client(db_conn, tenant, monkeypatch, epilogue=[slow], budget_s=0.2) as client:
        with caplog.at_level(logging.WARNING, logger="serve"):
            response = client.post("/agui", json=_run_payload("c1", "hi"))

    events = _sse_events(response.text)
    assert any(e["type"] == "RUN_FINISHED" for e in events)  # the reply itself completed
    assert not any("late follow-up" in (e.get("delta") or "") for e in events)  # the slow output was dropped
    assert any("budget exceeded" in r.getMessage() for r in caplog.records)
    # turn committed normally, not errored/cancelled
    assert _turn_statuses(db_conn, tenant, "c1") == ["ok"]


# --- normalized previous_annotations (ADR 0018) --------------------------


def _topic(text: TurnText) -> str:
    return "compensation" if "salary" in (text.user_text or "") else "other"


def test_previous_annotations_handed_to_producer_in_clean_list_shape(db_conn, tenant, monkeypatch):
    """`previous_annotations` arrives in the same `{dimension: [label]}` shape as `annotations`
    (not the raw stored record), so a producer diffs current vs previous the same way."""
    seen: list[tuple] = []

    async def spy(epilogue: Epilogue) -> list:
        seen.append((dict(epilogue.annotations), epilogue.previous_annotations))
        return []

    annotators = {"topic": Annotator(labels=("compensation", "other"), classify=_topic, version="v1")}
    with _client(db_conn, tenant, monkeypatch, annotators, epilogue=[spy], classify_inline=True) as client:
        client.post("/agui", json=_run_payload("c1", "what is the salary of X?"))
        client.post("/agui", json=_run_payload("c1", "and the weather?"))

    # turn 0: nothing stored before it
    assert seen[0][0] == {"topic": ["compensation"]}
    assert seen[0][1] is None
    # turn 1: previous is turn 0's stored labels, normalized to the clean list shape
    assert seen[1][1] == {"topic": ["compensation"]}


def test_normalize_stored_annotations_is_total_and_tolerates_missing_main():
    """The one place that knows the raw stored shape: primary-first list, tolerant of a custom render
    without `main` and of a `None`/non-dict record. Pure unit test — no DB."""
    assert normalize_stored_annotations(None) == {}
    assert normalize_stored_annotations({"t": {"main": "a", "additional": ["b", "c"]}}) == {"t": ["a", "b", "c"]}
    assert normalize_stored_annotations({"topic": {"main": "a"}}) == {"topic": ["a"]}
    assert normalize_stored_annotations({"topic": {"additional": ["b"]}}) == {"topic": ["b"]}  # no main
    assert normalize_stored_annotations({"topic": {"seen": [], "version": "1"}}) == {"topic": []}
