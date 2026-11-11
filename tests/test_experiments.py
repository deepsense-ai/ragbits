"""A/B experiments: enrolment, sticky variants, the agent-assignment seam, console routes, datasets."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import rb2
from ag_ui.core import BaseEvent, RunAgentInput, RunFinishedEvent, RunStartedEvent, UserMessage
from fastapi.testclient import TestClient
from pydantic import ValidationError
from rb2.analytics.datasets import DatasetContext
from rb2.auth.tables import AUTH_SCHEMA
from rb2.core.adapter import NoMemory, NoMemoryReason, TurnContext
from rb2.core.principal import SERVICE_ACCOUNT, Principal, Speaker
from rb2.core.runtime import AgentRuntime
from rb2.db import Database, apply_schemas
from rb2.experiments import Experiment, ExperimentInput, draw, enrolment, experiments
from rb2.experiments.analytics import assignments, conversations, datasets, scores
from rb2.experiments.service import ExperimentError, ExperimentService
from rb2.experiments.store import ASSIGNMENTS, EXPERIMENTS, EXPOSURES, SCHEMA, erase_conversation, erase_tenant
from rb2.history.tables import CONVERSATIONS, CORE_SCHEMA, LLM_CALLS, TURNS
from rb2.serve import configuration


def body(**overrides) -> dict:
    return {
        "name": "Shorter answers",
        "agent": "base",
        "status": "running",
        "variants": [{"id": "control", "agent": "base", "weight": 50}, {"id": "b", "agent": "variant", "weight": 50}],
        **overrides,
    }


def experiment(**overrides) -> Experiment:
    return Experiment(**body(**overrides), id="e" * 32, created_at="t", updated_at="t")


# --- enrolment and drawing --------------------------------------------------------------------


def test_pinned_members_win_and_listed_users_are_always_enrolled():
    e = experiment(segment={"members": {"ada": "b"}, "users": ["bob"], "roles": ["beta"], "traffic_percent": 0})
    assert enrolment(e, "t", "ada", [], None) == "pinned"
    assert enrolment(e, "t", "bob", [], None) == "listed"
    assert enrolment(e, "t", "cyd", ["beta"], None) is None  # traffic 0 samples nobody else


def test_a_user_list_alone_enrols_nobody_else():
    e = experiment(segment={"users": ["bob"]})
    assert enrolment(e, "t", "bob", [], None) == "listed"
    assert enrolment(e, "t", "cyd", [], None) is None


def test_roles_are_any_of_and_properties_all_of():
    e = experiment(segment={"roles": ["beta", "staff"], "user_properties": {"metadata.team": "support", "hd": "x.io"}})
    account = {"hd": "x.io", "metadata": {"team": "support"}}
    assert enrolment(e, "t", "u", ["staff"], account) == "segment"
    assert enrolment(e, "t", "u", ["other"], account) is None
    assert enrolment(e, "t", "u", ["beta"], {"hd": "x.io"}) is None
    assert enrolment(e, "t", "u", ["beta"], None) is None


def test_traffic_samples_a_stable_share_and_weights_split_it():
    e = experiment(
        segment={"traffic_percent": 30},
        variants=[{"id": "a", "agent": "base", "weight": 1}, {"id": "b", "agent": "variant", "weight": 3}],
    )
    users = [f"u{i}" for i in range(4000)]
    enrolled = [u for u in users if enrolment(e, "t", u, [], None)]
    assert 0.27 < len(enrolled) / len(users) < 0.33
    assert enrolled == [u for u in users if enrolment(e, "t", u, [], None)]  # stable
    share = sum(draw(e, "t", u) == "b" for u in enrolled) / len(enrolled)
    assert 0.70 < share < 0.80


def test_a_zero_weight_variant_is_never_drawn():
    e = experiment(variants=[{"id": "a", "agent": "base", "weight": 0}, {"id": "b", "agent": "variant", "weight": 5}])
    assert {draw(e, "t", f"u{i}") for i in range(200)} == {"b"}


@pytest.mark.parametrize(
    "overrides",
    [
        {"variants": [{"id": "a", "agent": "base"}]},
        {"variants": [{"id": "a", "agent": "base"}, {"id": "a", "agent": "variant"}]},
        {"variants": [{"id": "a", "agent": "base", "weight": 0}, {"id": "b", "agent": "variant", "weight": 0}]},
        {"segment": {"members": {"ada": "nope"}}},
        {"segment": {"traffic_percent": 101}},
        {"name": "  "},
        {"tenant": "x"},
    ],
)
def test_invalid_experiments_are_refused(overrides):
    with pytest.raises(ValidationError):
        ExperimentInput(**body(**overrides))


# --- assignment through the runtime -----------------------------------------------------------


class Named:
    def __init__(self, sdk: str) -> None:
        self.sdk = sdk
        self.served: list[str] = []

    async def stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        self.served.append(ctx.conversation_id)
        ctx.memory_outcome = NoMemory(NoMemoryReason.WITHHELD)
        yield RunStartedEvent(thread_id=ctx.conversation_id, run_id=ctx.run_input.run_id)
        yield RunFinishedEvent(thread_id=ctx.conversation_id, run_id=ctx.run_input.run_id)


def turn(thread: str, agent: str | None = "base") -> RunAgentInput:
    return RunAgentInput(
        thread_id=thread,
        run_id=f"run-{thread}",
        messages=[UserMessage(id=f"user-{thread}", content="hello")],
        state={},
        tools=[],
        context=[],
        forwarded_props={"agent": agent} if agent else {},
    )


async def _save(db, runtime, **overrides) -> dict:
    return await ExperimentService(db, runtime).save(ExperimentInput(**body(**overrides)))


async def _turn(runtime, principal, thread, agent="base", speaker=None):
    _ = [e async for e in await runtime.run_turn(principal, turn(thread, agent), channel="web", speaker=speaker)]


@pytest.fixture
def agents():
    return {"base": Named("base"), "variant": Named("variant"), "other": Named("other")}


async def test_an_enrolled_users_new_conversations_go_to_their_variant(tmp_path: Path, agents) -> None:
    runtime = AgentRuntime(extensions={"experiments": experiments()})
    async with runtime.lifespan(lambda: Database.open(tmp_path / "x.redb"), agents):
        db = runtime.db
        saved = await _save(db, runtime, segment={"members": {"ada": "b", "bob": "control"}})
        ada, bob, cyd = (Principal(u, "tenant") for u in ("ada", "bob", "cyd"))
        await _turn(runtime, ada, "a1")
        await _turn(runtime, ada, "a2", agent=None)  # the default agent is the base agent
        await _turn(runtime, bob, "b1")
        await _turn(runtime, cyd, "c1", agent="other")  # not the base agent: untouched
        exposures = await db.aread(lambda v: {k[1]: r for k, r in v.prefix(EXPOSURES)})
        stored = await db.aread(lambda v: v.get(ASSIGNMENTS, ("tenant", "ada", saved["id"])))
    assert agents["variant"].served == ["a1", "a2"] and agents["base"].served == ["b1"]
    assert agents["other"].served == ["c1"]
    assert set(exposures) == {"a1", "a2", "b1"}
    assert exposures["a1"]["variant"] == "b" and exposures["a1"]["agent"] == "variant"
    assert stored["variant"] == "b" and stored["source"] == "pinned"


async def test_a_drawn_variant_sticks_when_weights_change(tmp_path: Path, agents) -> None:
    runtime = AgentRuntime(extensions={"experiments": experiments()})
    async with runtime.lifespan(lambda: Database.open(tmp_path / "x.redb"), agents):
        db = runtime.db
        saved = await _save(
            db,
            runtime,
            variants=[{"id": "control", "agent": "base", "weight": 0}, {"id": "b", "agent": "variant", "weight": 1}],
        )
        ada = Principal("ada", "tenant")
        await _turn(runtime, ada, "a1")
        flipped = ExperimentInput(
            **body(
                variants=[{"id": "control", "agent": "base", "weight": 1}, {"id": "b", "agent": "variant", "weight": 0}]
            )
        )
        await ExperimentService(db, runtime).save(flipped, saved["id"])
        await _turn(runtime, ada, "a2")
        await _turn(runtime, Principal("bob", "tenant"), "b1")
    assert agents["variant"].served == ["a1", "a2"] and agents["base"].served == ["b1"]


async def test_stopped_experiments_and_non_people_are_left_alone(tmp_path: Path, agents) -> None:
    runtime = AgentRuntime(extensions={"experiments": experiments()})
    async with runtime.lifespan(lambda: Database.open(tmp_path / "x.redb"), agents):
        db = runtime.db
        saved = await _save(db, runtime, segment={"members": {"ada": "b", "svc": "b"}})
        location = Principal("svc", "tenant", kind=SERVICE_ACCOUNT)
        await _turn(runtime, location, "s1", speaker=Speaker("slack", "T:U"))
        await ExperimentService(db, runtime).save(ExperimentInput(**body(status="stopped")), saved["id"])
        await _turn(runtime, Principal("ada", "tenant"), "a1")
    assert agents["base"].served == ["s1", "a1"] and agents["variant"].served == []


async def test_a_switched_off_extension_assigns_nobody(tmp_path: Path, agents) -> None:
    runtime = AgentRuntime(extensions={"experiments": experiments()}, feature_flags={"experiments": False})
    async with runtime.lifespan(lambda: Database.open(tmp_path / "x.redb"), agents):
        await _save(runtime.db, runtime, segment={"members": {"ada": "b"}})
        await _turn(runtime, Principal("ada", "tenant"), "a1")
    assert agents["base"].served == ["a1"]


# --- the service ------------------------------------------------------------------------------


@pytest.fixture
def experiment_db(tmp_path):
    db = Database.open(tmp_path / "e.redb")
    apply_schemas(db, {"core": CORE_SCHEMA, "auth": AUTH_SCHEMA, "experiments": SCHEMA})
    yield db
    db.close()


class Runtime:
    adapters = {"base": None, "variant": None}


async def test_one_experiment_runs_per_base_agent_and_agents_must_exist(experiment_db):
    service = ExperimentService(experiment_db, Runtime())
    first = await service.save(ExperimentInput(**body()))
    assert first["started_at"] and first["created_at"]
    with pytest.raises(ExperimentError) as conflict:
        await service.save(ExperimentInput(**body(name="Second")))
    assert conflict.value.status == 409
    assert (await service.save(ExperimentInput(**body(name="Draft", status="draft"))))["started_at"] is None
    with pytest.raises(ExperimentError) as unknown:
        await service.save(ExperimentInput(**body(agent="ghost")))
    assert unknown.value.status == 422
    with pytest.raises(ExperimentError) as missing:
        await service.save(ExperimentInput(**body()), "f" * 32)
    assert missing.value.status == 404


def seed_exposure(db, experiment_id, tenant, cid, user, variant, agent):
    with db.write_sync("core") as tx:
        tx.put(
            CONVERSATIONS,
            (tenant, cid),
            {"status": "active", "user_id": user, "updated_at": "2026-01-01T00:00:00+00:00"},
        )
        tx.put(TURNS, (tenant, cid, 0, 0), {"status": "ok", "input_tokens": 10, "output_tokens": 5})
        tx.put(TURNS, (tenant, cid, 1, 0), {"status": "error", "input_tokens": 1, "output_tokens": 0})
        tx.put(LLM_CALLS, (tenant, cid, 0, 0), {"cost_usd": 0.25})
        tx.put(LLM_CALLS, (tenant, cid, 0, 1), {"cost_usd": None})
    with db.write_sync("experiments") as tx:
        tx.put(
            ASSIGNMENTS,
            (tenant, user, experiment_id),
            {"variant": variant, "source": "segment", "assigned_at": "2026-01-01T00:00:00+00:00"},
        )
        tx.put(
            EXPOSURES,
            (tenant, cid),
            {
                "experiment_id": experiment_id,
                "variant": variant,
                "agent": agent,
                "user_id": user,
                "assigned_at": "2026-01-01T00:00:00+00:00",
            },
        )


async def test_summary_counts_users_and_readable_conversations(experiment_db):
    service = ExperimentService(experiment_db, Runtime())
    saved = await service.save(ExperimentInput(**body()))
    seed_exposure(experiment_db, saved["id"], "t", "c1", "ada", "b", "variant")
    seed_exposure(experiment_db, saved["id"], "t", "c2", "bob", "control", "base")
    seed_exposure(experiment_db, saved["id"], "t", "c3", "bob", "control", "base")
    with experiment_db.write_sync("core") as tx:
        tx.put(CONVERSATIONS, ("t", "c3"), {"status": "deleted"})
    summary = await service.summary(saved["id"])
    assert summary["variants"] == [
        {"id": "control", "agent": "base", "users": 1, "conversations": 1},
        {"id": "b", "agent": "variant", "users": 1, "conversations": 1},
    ]
    await service.delete(saved["id"])
    rows = await experiment_db.aread(lambda v: (v.prefix(EXPERIMENTS), v.prefix(ASSIGNMENTS), v.prefix(EXPOSURES)))
    assert rows == ([], [], [])


def test_erasure_follows_the_conversation_and_the_tenant(experiment_db):
    seed_exposure(experiment_db, "e" * 32, "t", "c1", "ada", "b", "variant")
    seed_exposure(experiment_db, "e" * 32, "u", "c9", "zed", "b", "variant")
    with experiment_db.write_sync("experiments") as tx:
        assert erase_conversation(tx, "t", "c1") == {EXPOSURES.name: 1}
        assert tx.get(ASSIGNMENTS, ("t", "ada", "e" * 32)) is not None  # about the person, not the conversation
        assert erase_tenant(tx, "u") == {ASSIGNMENTS.name: 1, EXPOSURES.name: 1}


# --- console routes ---------------------------------------------------------------------------


def test_console_routes_are_signed_and_bounded(experiment_db, monkeypatch, launcher):
    monkeypatch.setattr(configuration, "discover_extensions", lambda: {})
    app = rb2.create_app()
    app.use(experiments())
    base = "/api/console/experiments"
    with TestClient(app.fastapi(db=experiment_db)) as client:
        read, manage = launcher.headers("experiments-read"), launcher.headers("experiments-manage")
        assert client.get(base).status_code == 401
        assert client.post(base, headers=read, json=body(agent="x")).status_code == 401
        described = client.get(base, headers=read)
        assert described.json()["contract"] == "ragbits.experiments.v1"
        assert described.headers["cache-control"] == "no-store"
        agent = (described.json()["agents"] or ["base"])[0]  # no agent registered here: names are unchecked
        payload = body(agent=agent, variants=[{"id": "a", "agent": agent}, {"id": "b", "agent": agent}])
        created = client.post(base, headers=manage, json=payload)
        assert created.status_code == 201, created.text
        eid = created.json()["id"]
        assert (
            client.put(f"{base}/{eid}", headers=manage, json={**payload, "status": "stopped"}).json()["status"]
            == "stopped"
        )
        assert client.get(f"{base}/{eid}/summary", headers=read).json()["variants"][0]["users"] == 0
        assert client.post(base, headers=manage, content="x" * 65537).status_code == 413
        assert client.post(base, headers=manage, json={**payload, "tenant": "x"}).status_code == 422
        assert client.put(f"{base}/not-an-id", headers=manage, json=payload).status_code == 422
        assert client.delete(f"{base}/{'f' * 32}", headers=manage).status_code == 404
        assert client.delete(f"{base}/{eid}", headers=manage).json() == {"deleted": True}


# --- datasets ---------------------------------------------------------------------------------


def _context(db) -> DatasetContext:
    return DatasetContext(dataset="experiments.x", db=db, operator=None, deadline=float("inf"))


def _query(dataset_id: str, filters=()):
    dataset = next(d for d in datasets() if d.id == dataset_id)
    return dataset.query(None, list(filters))


async def test_datasets_report_variants_with_additive_work(experiment_db):
    service = ExperimentService(experiment_db, Runtime())
    saved = await service.save(ExperimentInput(**body()))
    seed_exposure(experiment_db, saved["id"], "t", "c1", "ada", "b", "variant")
    seed_exposure(experiment_db, saved["id"], "t", "c2", "bob", "control", "base")

    users = assignments(
        _query("experiments.assignments", [{"column": "variant", "op": "eq", "value": "b"}]), _context(experiment_db)
    )
    assert [(r["user_id"], r["agent"], r["experiment"]) for r in users.rows] == [("ada", "variant", "Shorter answers")]

    rows = conversations(_query("experiments.conversations"), _context(experiment_db)).rows
    first = next(r for r in rows if r["conversation_id"] == "c1")
    assert first["turns"] == 2 and first["failed_turns"] == 1
    assert first["input_tokens"] == 11 and first["cost_usd"] == 0.25 and first["unpriced_calls"] == 1

    # No online evaluations installed: the scores dataset answers empty, not an error.
    assert scores(_query("experiments.scores"), _context(experiment_db)).rows == []


async def test_online_scores_are_split_by_variant(tmp_path):
    from rb2.evaluations.store import ONLINE
    from rb2.evaluations.store import SCHEMA as EVALUATIONS_SCHEMA

    db = Database.open(tmp_path / "s.redb")
    apply_schemas(db, {"core": CORE_SCHEMA, "experiments": SCHEMA, "evaluations": EVALUATIONS_SCHEMA})
    try:
        saved = await ExperimentService(db, Runtime()).save(ExperimentInput(**body()))
        seed_exposure(db, saved["id"], "t", "c1", "ada", "b", "variant")
        with db.write_sync("evaluations") as tx:
            score = {"metric_id": "helpful", "metric": "judge", "value": 0.8, "passed": True, "error": None}
            tx.put(
                ONLINE,
                ("t", "c1", "d" * 32),
                {"definition": "Live", "scores": [score], "scored_at": "2026-01-02T00:00:00+00:00"},
            )
        rows = scores(_query("experiments.scores"), _context(db)).rows
    finally:
        db.close()
    assert [(r["variant"], r["metric"], r["value"], r["definition"]) for r in rows] == [("b", "judge", 0.8, "Live")]
