"""Production selection, queue lifecycle and console gates over real storage backends."""

import asyncio
import threading

import pytest
import rb2
from fastapi.testclient import TestClient
from pydantic import ValidationError
from rb2.auth.tables import AUTH_SCHEMA, USERS
from rb2.core.events import USER_MESSAGE_EVENT
from rb2.db import Database, apply_schemas
from rb2.evaluations import Definition, Filters, Metric, MetricSpec, evaluations
from rb2.evaluations.selection import select, snapshot
from rb2.evaluations.service import EvaluationError, EvaluationService
from rb2.evaluations.store import MODULE, RESULTS, RUNS, SCHEMA, erase_conversation, erase_tenant
from rb2.history.tables import AGUI_EVENTS, CONVERSATIONS, CORE_SCHEMA
from rb2.serve import configuration


@pytest.fixture(params=["redb", "sqlite"])
def evaluation_db(tmp_path, request):
    db = (
        Database.open(tmp_path / "eval.redb")
        if request.param == "redb"
        else Database.open_sqlite(tmp_path / "eval.sqlite")
    )
    apply_schemas(db, {"core": CORE_SCHEMA, "auth": AUTH_SCHEMA, "evaluations": SCHEMA})
    yield db
    db.close()


def seed(
    db, tenant="t", cid="c", *, tools=("search",), label="billing", user="u", text="Refund completed", **overrides
):
    with db.write_sync("auth") as tx:
        tx.put(
            USERS, (user,), {"email": f"{user}@example.com", "disabled": False, "metadata": {"department": "support"}}
        )
    with db.write_sync("core") as tx:
        tx.put(
            CONVERSATIONS,
            (tenant, cid),
            {
                "status": "active",
                "user_id": user,
                "agent_id": "support",
                "updated_at": "revision1",
                "metadata": {"annotations": {"topic": {"main": label, "seen": ["old"]}}},
                **overrides,
            },
        )
        events = [
            {"type": "CUSTOM", "name": USER_MESSAGE_EVENT, "value": {"message_id": "u1", "content": "Help me"}},
            {"type": "TEXT_MESSAGE_START", "messageId": "a1", "role": "assistant"},
            {"type": "TEXT_MESSAGE_CONTENT", "messageId": "a1", "delta": text},
            *[{"type": "TOOL_CALL_START", "toolCallName": name, "toolCallId": str(i)} for i, name in enumerate(tools)],
        ]
        for i, event in enumerate(events):
            tx.put(AGUI_EVENTS, (tenant, cid, i), {"turn_index": 0, "event_type": event["type"], "event": event})


def definition(**filters):
    return Definition(
        name="Production quality",
        filters=Filters(**filters),
        metrics=[
            MetricSpec(id="messages", metric="message_count", minimum=2, maximum=2),
            MetricSpec(id="refund", metric="assistant_contains", text="refund", minimum=1),
        ],
    )


async def settled(service, run_id):
    for _ in range(300):
        run = await service.get(run_id)
        if run["status"] not in {"queued", "running"}:
            return run
        await asyncio.sleep(0.01)
    pytest.fail("Run did not settle")


def test_combined_filters_and_tenant_identity(evaluation_db):
    db = evaluation_db
    seed(db, "t1", "same")
    seed(db, "t2", "same", label="other")
    filters = Filters(
        annotations={"topic": ["billing"]},
        tools=["search"],
        min_messages=2,
        max_messages=2,
        user_properties={"metadata.department": "support", "disabled": False},
    )
    with db.read() as view:
        selected, stats = select(view, filters, threading.Event())
        assert selected == [(("t1", "same"), "revision1")]
        assert stats["scanned"] == 2
        assert select(view, Filters(annotations={"topic": ["old"]}), threading.Event())[0] == []
        assert select(view, Filters(user_properties={"disabled": 0}), threading.Event())[0] == []
        assert select(view, Filters(user_properties={"missing": None}), threading.Event())[0] == []
        assert select(view, Filters(tools=["other"]), threading.Event())[0] == []


def test_sampling_is_stable_capped_and_explicitly_truncated(evaluation_db, monkeypatch):
    from rb2.evaluations import selection

    for i in range(30):
        seed(evaluation_db, cid=str(i))
    with evaluation_db.read() as view:
        filters = Filters(sample_percent=50, max_conversations=3)
        first, stats = select(view, filters, threading.Event())
        assert len(first) == 3 and stats["capped"]
        assert select(view, filters, threading.Event())[0] == first
        assert select(view, Filters(sample_percent=0), threading.Event())[0] == []
        assert select(view, filters.model_copy(update={"sample_seed": "another"}), threading.Event())[0] != first
        monkeypatch.setattr(selection, "SCAN_LIMIT", 2)
        assert select(view, filters, threading.Event())[1]["truncated"]


def test_snapshot_and_chunks_follow_visible_messages(evaluation_db):
    seed(evaluation_db)
    with evaluation_db.write_sync("core") as tx:
        tx.put(
            AGUI_EVENTS,
            ("t", "c", 10),
            {
                "event": {
                    "type": "MESSAGES_SNAPSHOT",
                    "messages": [
                        {"id": "u2", "role": "user", "content": "New question"},
                        {
                            "id": "a2",
                            "role": "assistant",
                            "content": "New answer",
                            "toolCalls": [{"id": "call", "function": {"name": "lookup"}}],
                        },
                    ],
                }
            },
        )
        tx.put(AGUI_EVENTS, ("t", "c", 11), {"event": {"type": "TEXT_MESSAGE_CHUNK", "delta": "!"}})
    with evaluation_db.read() as view:
        conv = snapshot(view, "t", "c")
    assert [m.text for m in conv.messages] == ["New question", "New answer!"]
    assert conv.tools == ("lookup",)


async def test_run_snapshot_scores_and_history_survive_restart(evaluation_db):
    seed(evaluation_db)
    service = EvaluationService(evaluation_db)
    await service.start()
    try:
        saved = await service.save(definition())
        started = await service.submit(saved["id"])
        await service.save(definition(sample_percent=0), saved["id"])
        run = await settled(service, started["id"])
        assert run["status"] == "completed" and run["processed"] == 1
        assert run["definition"]["filters"]["sample_percent"] == 100
        assert [s["value"] for s in run["results"][0]["scores"]] == [2, 1]
        assert all(s["passed"] for s in run["results"][0]["scores"])
    finally:
        await service.stop()
    second = EvaluationService(evaluation_db)
    await second.start()
    try:
        assert (await second.get(started["id"]))["results"] == run["results"]
    finally:
        await second.stop()


async def test_erasure_wins_over_inflight_metric_and_tenant_erasure(evaluation_db):
    seed(evaluation_db)
    entered, release = asyncio.Event(), asyncio.Event()

    async def metric(conversation):
        entered.set()
        await release.wait()
        return 1

    service = EvaluationService(evaluation_db, [Metric("judge", "Judge", metric)])
    await service.start()
    try:
        saved = await service.save(Definition(name="Judge", metrics=[MetricSpec(id="j", metric="judge")]))
        run = await service.submit(saved["id"])
        await asyncio.wait_for(entered.wait(), 2)
        with evaluation_db.write_sync("core") as tx:
            row = tx.get(CONVERSATIONS, ("t", "c"))
            tx.put(CONVERSATIONS, ("t", "c"), {**row, "status": "deleted"})
        await service.write(lambda tx: erase_conversation(tx, "t", "c"))
        release.set()
        result = await settled(service, run["id"])
        assert result["results"] == [] and result["skipped"] == 1
        with evaluation_db.write_sync(MODULE.module_id) as tx:
            tx.put(RESULTS, ("t", "other", "run"), {"scores": []})
            tx.put(RESULTS, ("other", "other", "run"), {"scores": []})
            erase_tenant(tx, "t")
        with evaluation_db.read() as view:
            assert len(view.prefix(RESULTS)) == 1
    finally:
        release.set()
        await service.stop()


async def test_cancel_capacity_shutdown_and_queued_recovery(evaluation_db):
    seed(evaluation_db)
    entered, released = asyncio.Event(), asyncio.Event()

    async def metric(conversation):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            released.set()

    service = EvaluationService(evaluation_db, [Metric("judge", "Judge", metric)], concurrency=1, max_queued=1)
    await service.start()
    saved = await service.save(Definition(name="Judge", metrics=[MetricSpec(id="j", metric="judge")]))
    first = await service.submit(saved["id"])
    await asyncio.wait_for(entered.wait(), 2)
    second = await service.submit(saved["id"])
    with pytest.raises(EvaluationError) as refused:
        await service.submit(saved["id"])
    assert refused.value.status == 429
    assert (await service.cancel(second["id"]))["status"] == "cancelled"
    assert (await service.cancel(first["id"]))["status"] == "cancelled"
    await asyncio.wait_for(released.wait(), 2)
    await service.stop()
    # A committed queue row with no task (e.g. request cancellation or host crash) resumes.
    with evaluation_db.write_sync(MODULE.module_id) as tx:
        row = tx.get(RUNS, (second["id"],))
        row.update(status="queued", finished_at=None)
        tx.put(RUNS, (second["id"],), row)
        row = tx.get(RUNS, (first["id"],))
        row["status"] = "running"
        tx.put(RUNS, (first["id"],), row)

    async def quick(conversation):
        return 5

    restarted = EvaluationService(evaluation_db, [Metric("judge", "Judge", quick)])
    await restarted.start()
    try:
        assert (await restarted.get(first["id"]))["status"] == "error"
        assert (await settled(restarted, second["id"]))["status"] == "completed"
    finally:
        await restarted.stop()


async def test_metric_errors_timeout_and_unknown_registration(evaluation_db):
    seed(evaluation_db)

    async def broken(conversation):
        raise ValueError("secret transcript")

    async def slow(conversation):
        await asyncio.sleep(10)

    service = EvaluationService(
        evaluation_db, [Metric("broken", "Broken", broken), Metric("slow", "Slow", slow)], metric_timeout=0.02
    )
    await service.start()
    try:
        with pytest.raises(EvaluationError):
            await service.save(Definition(name="Missing", metrics=[MetricSpec(id="x", metric="unknown")]))
        saved = await service.save(Definition(name="Error", metrics=[MetricSpec(id="x", metric="broken")]))
        run = await service.submit(saved["id"])
        result = await settled(service, run["id"])
        assert result["results"][0]["scores"][0] == {
            "metric_id": "x",
            "value": None,
            "passed": None,
            "error": "Metric raised ValueError",
        }
        saved = await service.save(Definition(name="Timeout", metrics=[MetricSpec(id="x", metric="slow")]))
        result = await settled(service, (await service.submit(saved["id"]))["id"])
        assert result["status"] == "error" and result["error"] == "Metric timed out"
    finally:
        await service.stop()


@pytest.mark.parametrize(
    "body",
    [
        {"sample_percent": 101},
        {"sample_percent": float("nan")},
        {"min_messages": 3, "max_messages": 2},
        {"annotations": {"topic": []}},
        {"max_conversations": 1001},
        {"user_properties": {"roles": ["admin"]}},
    ],
)
def test_invalid_selection_is_refused(body):
    with pytest.raises(ValidationError):
        Filters(**body)


def test_console_routes_are_signed_bounded_and_configurable(evaluation_db, monkeypatch, launcher):
    monkeypatch.setattr(configuration, "discover_extensions", lambda: {})
    app = rb2.create_app()
    app.use(evaluations())
    base = "/api/console/evaluations"
    with TestClient(app.fastapi(db=evaluation_db)) as client:
        read, manage, run = [launcher.headers("evaluations-" + scope) for scope in ("read", "manage", "run")]
        assert client.get(base).status_code == 401
        assert client.get(base, headers=run).status_code == 401
        assert client.post(base + "/definitions", headers=read, json=definition().model_dump()).status_code == 401
        assert client.get(base, headers=read).json()["contract"] == "ragbits.evaluations.v1"
        saved = client.post(base + "/definitions", headers=manage, json=definition().model_dump())
        assert saved.status_code == 200 and saved.headers["cache-control"] == "no-store"
        assert (
            client.put(
                base + "/definitions/" + saved.json()["id"],
                headers=manage,
                json=definition(sample_percent=0).model_dump(),
            ).status_code
            == 200
        )
        assert client.post(base + "/runs", headers=run, json={"definition_id": saved.json()["id"]}).status_code == 202
        assert client.post(base + "/definitions", headers=manage, content="x" * 65537).status_code == 413
        assert (
            client.post(
                base + "/definitions", headers=manage, json={**definition().model_dump(), "tenant": "x"}
            ).status_code
            == 422
        )
        assert client.get(base + "/runs/missing", headers=read).status_code == 404


async def test_cancelled_callback_does_not_leave_a_running_job(evaluation_db):
    seed(evaluation_db)

    async def cancels_itself(conversation):
        raise asyncio.CancelledError()

    service = EvaluationService(evaluation_db, [Metric("cancel", "Cancelled", cancels_itself)])
    await service.start()
    try:
        saved = await service.save(Definition(name="Cancellation", metrics=[MetricSpec(id="c", metric="cancel")]))
        result = await settled(service, (await service.submit(saved["id"]))["id"])
        assert result["status"] == "error"
    finally:
        await service.stop()


async def test_timeout_retains_worker_until_stubborn_callback_exits(evaluation_db):
    seed(evaluation_db)
    released = asyncio.Event()
    entered = 0

    async def stubborn(conversation):
        nonlocal entered
        entered += 1
        while not released.is_set():
            try:
                await released.wait()
            except asyncio.CancelledError:
                pass
        return 1

    service = EvaluationService(
        evaluation_db, [Metric("stubborn", "Stubborn", stubborn)], concurrency=1, max_queued=1, metric_timeout=0.01
    )
    await service.start()
    try:
        saved = await service.save(Definition(name="Stubborn", metrics=[MetricSpec(id="s", metric="stubborn")]))
        first = await service.submit(saved["id"])
        assert (await settled(service, first["id"]))["status"] == "error"
        second = await service.submit(saved["id"])
        with pytest.raises(EvaluationError) as full:
            await service.submit(saved["id"])
        assert full.value.status == 429
        assert (await service.get(second["id"]))["status"] == "queued"
        assert entered == 1
        released.set()
        assert (await settled(service, second["id"]))["status"] == "completed"
    finally:
        released.set()
        await service.stop()


async def test_changed_and_purged_content_cannot_gain_scores(evaluation_db):
    seed(evaluation_db, cid="purged", replay_removed_at="yesterday")
    seed(evaluation_db, cid="erased", status="deleted")
    seed(evaluation_db)

    async def change(conversation):
        def update(tx):
            row = tx.get(CONVERSATIONS, ("t", "c"))
            tx.put(CONVERSATIONS, ("t", "c"), {**row, "updated_at": "revision2"})

        await evaluation_db.awrite(update, "core")
        return 1

    service = EvaluationService(evaluation_db, [Metric("change", "Change", change)])
    await service.start()
    try:
        saved = await service.save(Definition(name="Concurrent write", metrics=[MetricSpec(id="c", metric="change")]))
        run = await settled(service, (await service.submit(saved["id"]))["id"])
        assert run["selection"]["selected"] == 1
        assert run["skipped"] == 1 and not run["results"]
    finally:
        await service.stop()


async def test_user_property_filter_requires_an_account_directory(tmp_path):
    db = Database.open(tmp_path / "no-auth.redb")
    try:
        apply_schemas(db, {"core": CORE_SCHEMA, "evaluations": SCHEMA})
        service = EvaluationService(db)
        with pytest.raises(EvaluationError, match="account directory"):
            await service.save(definition(user_properties={"provider": "google"}))
    finally:
        db.close()
