"""Online evaluations (ADR 0271): metric providers, live scoring after turns, the scores dataset."""

from __future__ import annotations

import asyncio
import importlib.metadata

import pytest
from rb2.analytics.datasets import DatasetContext
from rb2.auth.tables import AUTH_SCHEMA
from rb2.db import Database, apply_schemas
from rb2.evaluations import Definition, Filters, Metric, MetricSpec, _merge, discover_metrics, evaluations
from rb2.evaluations.analytics import datasets, scores
from rb2.evaluations.online import MAX_PENDING
from rb2.evaluations.service import EvaluationService
from rb2.evaluations.store import ONLINE, SCHEMA, erase_conversation
from rb2.history.tables import CONVERSATIONS, CORE_SCHEMA
from test_evaluations import seed


@pytest.fixture
def online_db(tmp_path):
    db = Database.open(tmp_path / "online.redb")
    apply_schemas(db, {"core": CORE_SCHEMA, "auth": AUTH_SCHEMA, "evaluations": SCHEMA})
    yield db
    db.close()


async def judge(conversation):
    return 0.75 if any("refund" in m.text.lower() for m in conversation.messages) else 0.25


async def broken(conversation):
    raise RuntimeError("judge down")


METRICS = (Metric("judge", "Helpfulness judge", judge, version="2"), Metric("broken", "Broken", broken))


def online(**filters) -> Definition:
    return Definition(
        name="Live quality",
        online=True,
        filters=Filters(**filters),
        metrics=[
            MetricSpec(id="helpful", metric="judge", minimum=0.5),
            MetricSpec(id="fails", metric="broken"),
            MetricSpec(id="count", metric="message_count"),
        ],
    )


async def test_an_online_definition_scores_a_matching_conversation(online_db):
    seed(online_db, cid="c1")
    seed(online_db, cid="c2", label="other")
    service = EvaluationService(online_db, METRICS)
    saved = await service.save(online(annotations={"topic": ["billing"]}))
    await service.save(online().model_copy(update={"online": False, "name": "Queued only"}))
    assert await service.online.score("t", "c1") == 1
    assert await service.online.score("t", "c2") == 0
    row = await online_db.aread(lambda v: v.get(ONLINE, ("t", "c1", saved["id"])))
    assert row["definition"] == "Live quality" and row["metric_versions"] == {
        "judge": "2",
        "broken": "1",
        "message_count": "1",
    }
    by_id = {score["metric_id"]: score for score in row["scores"]}
    assert by_id["helpful"] == {"metric_id": "helpful", "metric": "judge", "value": 0.75, "passed": True, "error": None}
    assert by_id["fails"]["error"] == "Metric raised RuntimeError" and by_id["fails"]["value"] is None
    assert by_id["count"]["value"] == 2


async def test_sampling_and_erasure_apply_to_online_scores(online_db):
    seed(online_db, cid="c1")
    service = EvaluationService(online_db, METRICS)
    await service.save(online(sample_percent=0))
    assert await service.online.score("t", "c1") == 0
    saved = await service.save(online())
    await service.online.score("t", "c1")
    with online_db.write_sync("evaluations") as tx:
        assert erase_conversation(tx, "t", "c1")[ONLINE.name] == 1
    assert await online_db.aread(lambda v: v.get(ONLINE, ("t", "c1", saved["id"]))) is None


async def test_a_turn_only_offers_the_conversation_and_the_worker_scores_it(online_db):
    seed(online_db, cid="c1")
    service = EvaluationService(online_db, METRICS)
    saved = await service.save(online())
    await service.start()
    try:
        for _ in range(3):
            service.online.offer("t", "c1")
        assert len(service.online.pending) <= 1
        for _ in range(200):
            if await online_db.aread(lambda v: v.get(ONLINE, ("t", "c1", saved["id"]))):
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("the worker never scored the conversation")
    finally:
        await service.stop()


async def test_stop_ends_the_worker_even_when_a_cancellation_is_swallowed(online_db, monkeypatch):
    """Python 3.10's ``wait_for`` can swallow a cancellation that lands as the metric finishes; the
    worker must still stop instead of going back to wait and hanging the host's shutdown."""
    seed(online_db, cid="c1")
    service = EvaluationService(online_db, METRICS)
    await service.save(online())
    scoring = asyncio.Event()

    async def swallowing_score(tenant, conversation_id):
        scoring.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            return 0  # the lost cancellation

    monkeypatch.setattr(service.online, "score", swallowing_score)
    await service.start()
    service.online.offer("t", "c1")
    await asyncio.wait_for(scoring.wait(), 2)
    await asyncio.wait_for(service.stop(), 2)
    assert service.online.worker is None


def test_the_pending_queue_is_bounded(online_db):
    service = EvaluationService(online_db, METRICS)
    for i in range(MAX_PENDING + 5):
        service.online.offer("t", f"c{i}")
    assert len(service.online.pending) == MAX_PENDING and service.online.dropped == 5


async def test_the_scores_dataset_hides_erased_conversations(online_db):
    seed(online_db, cid="c1")
    seed(online_db, cid="c2")
    service = EvaluationService(online_db, METRICS)
    await service.save(online())
    await service.online.score("t", "c1")
    await service.online.score("t", "c2")
    with online_db.write_sync("core") as tx:
        tx.put(CONVERSATIONS, ("t", "c2"), {"status": "deleted"})
    dataset = datasets()[0]
    query = dataset.query(None, [{"column": "metric_id", "op": "eq", "value": "helpful"}])
    context = DatasetContext(dataset=dataset.id, db=online_db, operator=None, deadline=float("inf"))
    rows = scores(query, context).rows
    assert [(r["conversation_id"], r["metric"], r["value"]) for r in rows] == [("c1", "judge", 0.75)]


class _EntryPoint:
    def __init__(self, name, answer):
        self.name, self._answer = name, answer

    def load(self):
        return self._answer


def test_metric_providers_are_discovered_and_never_shadow_the_application(monkeypatch):
    provided = Metric("judge", "Provider judge", judge)
    extra = Metric("tone", "Tone", judge)

    def boom():
        raise RuntimeError("bad provider")

    eps = [_EntryPoint("a", lambda: provided), _EntryPoint("b", lambda: [extra]), _EntryPoint("c", boom)]
    monkeypatch.setattr(
        importlib.metadata, "entry_points", lambda group: eps if group == "rb2.evaluations.metrics" else []
    )
    assert [m.id for m in discover_metrics()] == ["judge", "tone"]
    mine = Metric("judge", "Application judge", judge, version="9")
    # The application's own "judge" wins; the provider's "tone" is added after it.
    assert _merge([mine], discover_metrics()) == (mine, extra)
    assert evaluations(mine).hooks is not None  # the merged set validates and installs the online hook
