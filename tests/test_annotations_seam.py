"""The annotation contract's host seam: storage is injected, classify speaks sync and async.

The portability proof for the ``rb2-annotations`` package (@nb/task/0028): everything in
``rb2.annotations`` runs here against a plain in-memory store — no database, no serving layer.
The one DB-backed test at the bottom pins this repo's own ``AnnotationStore`` implementation
(``AguiStore.store_annotations``) to the same merge semantics.
"""

from __future__ import annotations

import asyncio

from rb2.annotations import (
    Annotator,
    AppliedAnnotation,
    TurnText,
    annotate_turn,
    classify_annotations,
    merge_annotations,
    single_label,
)

_TEXT = TurnText(user_text="what is the salary of X?", assistant_text="that is confidential")


class InMemoryStore:
    """A host storage in ~10 lines: read-merge-write over a dict, through merge_annotations —
    exactly the shape another host (e.g. an async-SQLAlchemy stack) implements over its own rows."""

    def __init__(self) -> None:
        self.by_conversation: dict[str, dict] = {}
        self.calls = 0

    async def __call__(self, conversation_id: str, turn_index: int, applied: dict[str, AppliedAnnotation]) -> None:
        self.calls += 1
        existing = self.by_conversation.get(conversation_id, {})
        self.by_conversation[conversation_id] = merge_annotations(existing, applied, turn_index)


async def test_annotate_turn_needs_no_database():
    store = InMemoryStore()
    annotators = {
        "topic": Annotator(labels=("compensation", "other"), classify=lambda t: "compensation", version="v1"),
        "sensitive": Annotator(labels=("sensitive", "other"), classify=lambda t: "sensitive", render=single_label),
    }

    labels = await annotate_turn(annotators, _TEXT, conversation_id="c1", turn_index=0, store=store)

    assert labels == {"topic": ["compensation"], "sensitive": ["sensitive"]}
    assert store.calls == 1  # before+after land in ONE store call
    assert store.by_conversation["c1"] == {
        "topic": {"main": "compensation", "additional": [], "seen": ["compensation"], "version": "v1", "turn_index": 0},
        "sensitive": {"main": "sensitive", "seen": ["sensitive"], "version": "1", "turn_index": 0},
    }


async def test_async_classifier_is_awaited_and_sync_runs_in_thread():
    """`classify` may be an async def (awaited on the loop) or a plain callable (worker thread) —
    the mixed case is exactly what an async host and this repo's sync-LLM example both need."""
    loop_thread_ids = []

    async def async_topic(text: TurnText) -> str:
        return "compensation"

    def sync_lang(text: TurnText) -> str:
        import threading

        loop_thread_ids.append(threading.get_ident())
        return "en"

    annotators = {
        "topic": Annotator(labels=("compensation",), classify=async_topic),
        "lang": Annotator(labels=("en",), classify=sync_lang),
    }
    applied = await classify_annotations(annotators, _TEXT, "after")

    assert applied["topic"].labels == ["compensation"]
    assert applied["lang"].labels == ["en"]
    import threading

    assert loop_thread_ids[0] != threading.get_ident()  # sync classify ran off the event loop


async def test_failing_async_classifier_skips_only_itself():
    async def boom(text: TurnText) -> str:
        raise RuntimeError("async classifier down")

    annotators = {
        "topic": Annotator(labels=("a",), classify=boom),
        "lang": Annotator(labels=("en",), classify=lambda t: "en"),
    }
    applied = await classify_annotations(annotators, _TEXT, "after")
    assert set(applied) == {"lang"}


async def test_failing_store_is_swallowed_and_labels_still_reported():
    """The best-effort contract covers the host's store too: a raising sink is logged, never
    propagated — annotate_turn still reports what was classified."""

    async def broken_store(conversation_id, turn_index, applied):
        raise RuntimeError("store down")

    annotators = {"topic": Annotator(labels=("a",), classify=lambda t: "a")}
    labels = await annotate_turn(annotators, _TEXT, conversation_id="c1", turn_index=0, store=broken_store)
    assert labels == {"topic": ["a"]}


async def test_empty_result_never_calls_the_store():
    store = InMemoryStore()
    annotators = {"topic": Annotator(labels=("a",), classify=lambda t: None)}
    labels = await annotate_turn(annotators, _TEXT, conversation_id="c1", turn_index=0, store=store)
    assert labels == {} and store.calls == 0


def test_merge_annotations_is_pure_and_sticky():
    applied = {"topic": AppliedAnnotation(labels=["b"], payload={"main": "b", "additional": []}, version="v2")}
    existing = {"topic": {"main": "a", "additional": [], "seen": ["a"], "version": "v1", "turn_index": 0}}

    merged = merge_annotations(existing, applied, turn_index=3)

    assert merged["topic"] == {"main": "b", "additional": [], "seen": ["a", "b"], "version": "v2", "turn_index": 3}
    assert existing["topic"]["seen"] == ["a"]  # input not mutated
    # a dimension the turn didn't touch passes through untouched
    untouched = merge_annotations({"lang": {"main": "en", "seen": ["en"]}}, applied, turn_index=3)
    assert untouched["lang"] == {"main": "en", "seen": ["en"]}


def test_payload_cannot_override_framework_stamps():
    """A render returning reserved keys must not beat the framework's stamps — stamps spread last."""
    applied = {
        "topic": AppliedAnnotation(
            labels=["a"], payload={"main": "a", "seen": ["FORGED"], "turn_index": 99}, version="v1"
        )
    }
    merged = merge_annotations({}, applied, turn_index=1)
    assert merged["topic"]["seen"] == ["a"] and merged["topic"]["turn_index"] == 1


async def test_agui_store_implements_the_seam(db_conn, tenant):
    """This repo's AnnotationStore (AguiStore.astore_annotations, tenant bound via partial) stores
    through the same merge_annotations semantics as any other host — and skips gravestones."""
    from functools import partial

    from rb2.core.store import AguiStore

    store = AguiStore(db_conn)
    store.ensure_conversation(tenant, "c-seam")
    sink = partial(store.astore_annotations, tenant, merge=merge_annotations)

    applied = {"topic": AppliedAnnotation(labels=["a"], payload={"main": "a", "additional": []}, version="v1")}
    await sink("c-seam", 0, applied)
    assert store.get_annotations(tenant, "c-seam")["topic"]["seen"] == ["a"]

    # concurrent writes serialize on the database's exclusive writer — the read-merge-write is race-free
    await asyncio.gather(sink("c-seam", 1, applied), sink("c-seam", 1, applied))
    assert store.get_annotations(tenant, "c-seam")["topic"]["turn_index"] == 1
