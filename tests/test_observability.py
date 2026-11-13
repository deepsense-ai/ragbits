"""Lifecycle and persistence observability (T20), and the bound its labels are under.

Two claims, and everything below is one of them:

1. **An injected fault produces its own actionable signal.** A refused commit, a failed commit, a
   lost capability, a busy conversation, an exhausted connection budget and an undecodable store
   are six different things an operator would do six different things about, so they are six
   different series and three separately named health components — never one "errors" counter and
   one "unhealthy" flag.
2. **Nothing identifying is ever a label.** ADR 0127 §7 salts the conversation and principal
   identifiers so they do not leave the host; a metric label leaves the host. Every label value on
   every series comes from a set declared with the metric, and the tests below build a registry in
   *strict* mode so an undeclared value is an exception here rather than an ``other`` bucket in
   production.

The commit and store cases run against every record backend through ``storage_db``: what a commit
signals is a storage fact, so it is asserted where the storage is.
"""

from __future__ import annotations

import base64
import json
import re
from datetime import datetime, timezone

import pytest
from rb2.core.metrics import UnboundedLabel, compare
from rb2.core.persistence import PersistencePolicyError
from rb2.db import Context, Database, apply_schemas, observe
from rb2.history import host_schema as hs
from rb2.history.tables import CONVERSATIONS, CORE, CORE_SCHEMA
from rb2.host import observability as obs
from rb2.host.commit_pipeline import REFUSED_POLICY, HostCommitPipeline
from rb2.host.session import SessionAuthority

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

NOW = datetime(2026, 9, 16, 12, 0, tzinfo=timezone.utc)

#: The identifiers a real deployment hands this code on every turn. Not one of them may appear in
#: the exposition, whatever else changes.
SECRETS = (
    "conversation-9f2a",
    "alice@example.com",
    "tenant-acme",
    "run-7c1d",
    "ragbits1c.eyJzdWIiOiJhbGljZSJ9.signature",
)


@pytest.fixture(autouse=True)
def clean_metrics():
    """A strict registry and a clean health model per test, and no observer left subscribed.

    Strict on purpose: in a serving process an undeclared label value is folded into ``other`` so
    that a metric can never fail a turn, but in a test that silence would hide exactly the mistake
    these tests exist to catch.
    """
    metrics = obs.reset_metrics(strict=True)
    health = obs.reset_health()
    observe.clear_observers()
    yield metrics, health
    observe.clear_observers()


@pytest.fixture
def metrics(clean_metrics) -> obs.HostMetrics:
    return clean_metrics[0]


@pytest.fixture
def health(clean_metrics) -> obs.HostHealth:
    return clean_metrics[1]


# --- the bound ----------------------------------------------------------------------------------


class TestBoundedLabels:
    def test_a_metric_cannot_be_declared_with_an_open_label(self, metrics):
        """There is no such thing as a label whose values are "whatever the caller passes"."""
        with pytest.raises(ValueError):
            metrics.registry.counter("ragbits_test_open", "help", labels={"conversation": []})

    def test_an_undeclared_label_value_is_refused_in_strict_mode(self, metrics):
        with pytest.raises(UnboundedLabel):
            metrics.commits.inc(outcome="committed", reason="none", backend="a-new-backend")

    def test_an_undeclared_label_value_is_folded_into_other_when_serving(self):
        """A serving process never fails a turn over a metric: the value lands in one anonymous
        bucket, whose presence is itself the alert."""
        serving = obs.HostMetrics()
        serving.read_served("conversation-9f2a", seconds=0.01, rows=1)
        text = serving.render_prometheus()
        assert 'operation="other"' in text
        assert "conversation-9f2a" not in text

    def test_the_wrong_labels_are_a_programming_error(self, metrics):
        with pytest.raises(ValueError):
            metrics.commits.inc(outcome="committed")

    def test_declaring_the_same_metric_twice_with_a_different_shape_is_refused(self, metrics):
        metrics.registry.counter("ragbits_test_twice", "help", labels={"outcome": ("ok",)})
        metrics.registry.counter("ragbits_test_twice", "help", labels={"outcome": ("ok",)})
        with pytest.raises(ValueError):
            metrics.registry.counter("ragbits_test_twice", "help", labels={"outcome": ("ok", "no")})

    def test_every_rendered_label_value_is_one_the_module_declared(self, metrics):
        """The exposition, read back: nothing in it can have come from a request."""
        metrics.commit_finished(outcome="committed", seconds=0.2, events=3)
        metrics.capability_checked("stale_generation")
        metrics.read_served("history", seconds=0.1, rows=10, byte_size=2048)
        metrics.claims.inc(outcome="busy", backend="sqlite")
        declared = set()
        for values in (
            obs.MODES,
            obs.BACKENDS,
            obs.COMMIT_OUTCOMES,
            obs.COMMIT_REASONS,
            obs.COMMIT_PHASES,
            obs.READ_OPERATIONS,
            obs.CAPABILITY_OUTCOMES,
            obs.ADMISSION_OUTCOMES,
            obs.POOLS,
            obs.CLAIM_OUTCOMES,
            ("fail_closed", "fail_open", "tool", "history"),
            ("read", "write", "commit", "abort", "closed", "error", "total", "idle", "size"),
            ("transaction", "claim", "placed", "capacity", "not_ready", "unavailable", "refused"),
        ):
            declared.update(values)
        for name, labels, _ in _samples(metrics):
            for label, value in labels.items():
                if label == "le":
                    continue
                assert value in declared, f"{name}: {label}={value!r} is not a declared value"


# --- the baseline -------------------------------------------------------------------------------


class TestBaseline:
    def test_a_snapshot_carries_the_host_s_identity_with_its_numbers(self):
        metrics = obs.configure_metrics(mode="conversation", backend="postgres", strict=True)
        metrics.commit_finished(outcome="committed", seconds=0.1)
        snapshot = metrics.snapshot()
        assert (snapshot["mode"], snapshot["backend"]) == ("conversation", "postgres")
        assert "ragbits_host_commits_total" in snapshot["metrics"]

    def test_a_cutover_comparison_reads_counters_as_deltas_and_gauges_as_levels(self, metrics):
        """The pre-cutover baseline and the post-cutover reading, which is what T29 does with
        these: a counter that went from 10 to 14 moved by four, a gauge that reads 5 *is* five."""
        metrics.commit_finished(outcome="committed", seconds=0.1)
        metrics.pool_connections.set(2, pool="claim", state="total")
        baseline = metrics.snapshot()

        for _ in range(3):
            metrics.commit_finished(outcome="committed", seconds=0.1)
        metrics.pool_connections.set(5, pool="claim", state="total")
        diff = obs.compare_snapshots(baseline, metrics.snapshot())

        commits = _changed(diff, "ragbits_host_commits_total")
        assert commits[0]["change"] == 3
        connections = _changed(diff, "ragbits_store_connections")
        assert connections[0]["change"] == 5

    def test_a_series_that_only_appears_after_the_cutover_is_named_rather_than_dropped(self, metrics):
        baseline = metrics.snapshot()
        metrics.claims.inc(outcome="budget_exhausted", backend="postgres")
        diff = compare(baseline, metrics.snapshot())
        assert any(entry["name"] == "ragbits_store_claims_total" for entry in diff["only_in_current"])


# --- the store's own faults ----------------------------------------------------------------------


class TestStoreSignals:
    def test_the_bridge_tells_a_busy_conversation_from_an_exhausted_budget(self, metrics, health):
        """The distinction the whole claim design rests on: one is a user talking to themselves
        twice, the other is the deployment being out of connections."""
        obs.install_store_observer(metrics)
        obs.install_store_health(health)
        observe.emit(observe.CLAIM_ATTEMPT, outcome="busy", wait_s=0.001, backend="postgres")
        assert metrics.claims.value(outcome="busy", backend="postgres") == 1
        assert health.readiness()["ready"], "a busy conversation is not a health problem"

        observe.emit(observe.CLAIM_ATTEMPT, outcome="budget_exhausted", wait_s=0.0, backend="postgres")
        answer = health.readiness()
        assert metrics.claims.value(outcome="budget_exhausted", backend="postgres") == 1
        assert answer["status"] == "capacity_exhausted"
        assert answer["components"]["store"]["status"] == "ok"

    def test_pool_exhaustion_is_capacity_and_a_failed_transaction_is_a_store_failure(self, metrics, health):
        obs.install_store_observer(metrics)
        obs.install_store_health(health)
        observe.emit(observe.POOL_ACQUIRE, pool="transaction", wait_s=30.0, reused=False, outcome="exhausted")
        assert metrics.pool_exhaustions.value(pool="transaction") == 1
        assert health.readiness()["status"] == "capacity_exhausted"

        observe.emit(observe.TXN_FINISH, mode="write", outcome="error", seconds=0.2, backend="postgres")
        assert health.readiness()["status"] == "store_unavailable"
        assert metrics.store_failures.value(operation="transaction", backend="postgres") == 1

    def test_the_writer_guard_wait_is_its_own_series(self, metrics):
        obs.install_store_observer(metrics)
        observe.emit(observe.WRITE_GUARD, wait_s=1.5, backend="postgres")
        assert metrics.writer_guard_seconds.count(backend="postgres") == 1
        assert metrics.writer_guard_seconds.sum(backend="postgres") == pytest.approx(1.5)

    def test_a_read_that_merely_closed_is_not_an_error(self, metrics, health):
        obs.install_store_observer(metrics)
        obs.install_store_health(health)
        observe.emit(observe.TXN_FINISH, mode="read", outcome="abort", seconds=0.01, backend="sqlite")
        assert metrics.transaction_seconds.count(mode="read", outcome="closed", backend="sqlite") == 1
        assert health.readiness()["ready"]

    def test_an_observer_that_raises_never_breaks_the_store(self):
        observe.add_observer(lambda event, fields: (_ for _ in ()).throw(RuntimeError("boom")))
        observe.emit(observe.WRITE_GUARD, wait_s=0.1, backend="sqlite")  # must not raise

    def test_the_bridge_covers_every_event_the_store_emits(self, metrics):
        """A new store event without a home here would be a fact nobody sees."""
        obs.install_store_observer(metrics)
        for event in observe.EVENTS:
            observe.emit(
                event,
                pool="claim",
                outcome="granted" if event == observe.CLAIM_ATTEMPT else "acquired",
                wait_s=0.0,
                reused=True,
                seconds=0.0,
                mode="read",
                size=4,
                total=1,
                idle=1,
                backend="sqlite",
            )

    def test_a_real_busy_conversation_is_counted_on_every_backend(self, storage_db, metrics):
        """Through the backend itself, not a synthetic event: a second claim on one conversation
        is refused, and the refusal is *busy* rather than capacity or an error."""
        apply_schemas(storage_db, {"core": CORE_SCHEMA})
        obs.install_store_observer(metrics)
        backend = _backend_name(storage_db)
        first = storage_db.try_claim_conversation("tenant-acme", "conversation-9f2a")
        try:
            assert first is not None
            assert storage_db.try_claim_conversation("tenant-acme", "conversation-9f2a") is None
        finally:
            if first is not None:
                first.close()
        assert metrics.claims.value(outcome="granted", backend=backend) == 1
        assert metrics.claims.value(outcome="busy", backend=backend) == 1
        assert metrics.claims.value(outcome="budget_exhausted", backend=backend) == 0
        assert "conversation-9f2a" not in metrics.render_prometheus()

    def test_a_real_write_records_the_guard_wait_and_the_transaction(self, storage_db, metrics):
        apply_schemas(storage_db, {"core": CORE_SCHEMA})
        obs.install_store_observer(metrics)
        backend = _backend_name(storage_db)
        if backend == "redb":
            pytest.skip("the redb native backend has no writer-guard seam; T31 retires it")
        with storage_db.write_sync(CORE.module_id, replicate=Context("tenant-acme", "conversation-9f2a")) as txn:
            txn.put(CONVERSATIONS, ("tenant-acme", "conversation-9f2a"), _a_conversation())
        assert metrics.writer_guard_seconds.count(backend=backend) >= 1
        assert metrics.transaction_seconds.count(mode="write", outcome="commit", backend=backend) >= 1


# --- commits ---------------------------------------------------------------------------------


@pytest.fixture
def db(storage_db: Database) -> Database:
    apply_schemas(storage_db, {"core": CORE_SCHEMA, hs.HOST.module_id: hs.HOST_SCHEMA})
    return storage_db


@pytest.fixture
def authority(db: Database) -> SessionAuthority:
    return SessionAuthority(db, secret=b"0" * 32, commit_pipeline=HostCommitPipeline(db), clock=lambda: NOW)


@pytest.fixture
def run(db: Database) -> hs.RunRecord:
    with db.write_sync(CORE.module_id, replicate=Context("tenant-acme", "conversation-9f2a")) as txn:
        txn.put(CONVERSATIONS, ("tenant-acme", "conversation-9f2a"), _a_conversation())
    return hs.admit_run(
        db,
        hs.RunRecord(
            run_id="run-7c1d",
            project="travel",
            tenant="tenant-acme",
            principal="alice@example.com",
            conversation_id="conversation-9f2a",
            scope="travel--tenant-acme--conversation-9f2a",
            mode="conversation",
            revision="default",
            generation=1,
            admitted_at=NOW,
        ),
    )


@pytest.fixture
def session(authority: SessionAuthority, run: hs.RunRecord):
    return authority.open(authority.issue(run))


class Refusing:
    """A persistence policy that will not have this turn — a key service being down, say."""

    def prepare(self, record):
        raise PersistencePolicyError("no key")


class Exploding:
    """A pipeline whose write fails, which is what a store outage looks like from here."""

    def __call__(self, txn, scope, record):
        raise RuntimeError("the store is gone")


class TestCommitSignals:
    def test_a_committed_turn_is_timed_in_both_phases_and_counted_once(self, session, metrics):
        session.commit(_a_record())
        assert metrics.commits.value(outcome="committed", reason="none", backend=metrics.backend) == 1
        for phase in ("prepare", "write", "total"):
            assert metrics.commit_seconds.count(phase=phase, outcome="committed", backend=metrics.backend) == 1
        assert metrics.commit_events.count(outcome="committed") == 1

    def test_a_refused_turn_carries_the_reason_an_operator_acts_on(self, db, session, metrics):
        session._authority.commit_pipeline = HostCommitPipeline(db, policy=Refusing())
        outcome = session.commit(_a_record())
        assert outcome.status == hs.COMMIT_REFUSED
        assert metrics.commits.value(outcome="refused", reason=REFUSED_POLICY, backend=metrics.backend) == 1
        assert metrics.commits.value(outcome="committed", reason="none", backend=metrics.backend) == 0

    def test_a_store_outage_is_failed_and_not_refused(self, session, metrics):
        """The distinction a runtime and an operator both need: refused is final and is the
        application's answer; failed is the store's, and is an incident."""
        session._authority.commit_pipeline = Exploding()
        assert session.commit(_a_record()).status == hs.COMMIT_FAILED
        assert metrics.commits.value(outcome="failed", reason="none", backend=metrics.backend) == 1
        assert metrics.commits.value(outcome="refused", reason=REFUSED_POLICY, backend=metrics.backend) == 0
        assert metrics.commit_seconds.count(phase="write", outcome="failed", backend=metrics.backend) == 1

    def test_a_replaced_runtime_s_late_commit_is_its_own_signal(self, db, authority, run, metrics):
        """A fenced generation is not a failure and not a refusal: the run may not write, and the
        series says so — with the generation counted, never labelled."""
        session = authority.open(authority.issue(run))
        with db.write_sync(hs.HOST.module_id) as txn:
            hs.revoke_replaced_generations_in(txn, run.scope, 2)
        from rb2.host.errors import StaleGeneration

        # `stale_generation`, not `revoked`: agent-image v2 makes them different instructions to the
        # runtime (exit, versus stop and report), and the series keeps them apart for the same reason.
        with pytest.raises(StaleGeneration):
            session.commit(_a_record())
        assert metrics.capability_checks.value(outcome="stale_generation", mode=metrics.mode) == 1
        assert metrics.stale_generations.value(mode=metrics.mode) == 1
        assert metrics.capability_checks.value(outcome="revoked", mode=metrics.mode) == 0
        assert metrics.commits.value(outcome="committed", reason="none", backend=metrics.backend) == 0
        assert "generation=" not in metrics.render_prometheus()

    def test_a_retried_commit_is_not_a_second_turn(self, session, metrics):
        record = _a_record()
        session.commit(record)
        session.commit(record)
        assert metrics.commits.value(outcome="committed", reason="none", backend=metrics.backend) == 1
        assert metrics.commit_retries.value(outcome="committed") == 1

    def test_the_capability_gate_answers_in_the_runtime_s_own_vocabulary(self, authority, run, metrics):
        session = authority.open(authority.issue(run))
        session.history()
        hs.release_run(authority.db, run.run_id)
        from rb2.host.errors import CapabilityRevoked

        with pytest.raises(CapabilityRevoked):
            session.history()
        assert metrics.capability_checks.value(outcome="ok", mode=metrics.mode) >= 1
        assert metrics.capability_checks.value(outcome="revoked", mode=metrics.mode) == 1

    def test_an_admission_is_counted_where_the_capability_is_minted(self, authority, run, metrics):
        authority.issue(run)
        assert metrics.admissions.value(outcome="admitted", mode=metrics.mode) >= 1
        assert metrics.runs_live.value(mode=metrics.mode) >= 1
        live = metrics.runs_live.value(mode=metrics.mode)
        metrics.admission_released()
        assert metrics.runs_live.value(mode=metrics.mode) == live - 1
        for _ in range(10):
            metrics.admission_released()  # a release for a run this host never admitted
        assert metrics.runs_live.value(mode=metrics.mode) == 0


# --- scoped reads ---------------------------------------------------------------------------------


class TestScopedReads:
    def test_a_history_page_reports_its_rows(self, session, metrics):
        session.commit(_a_record())
        page = session.history()
        assert metrics.read_rows_total.value(operation="history") == len(page.events)
        assert metrics.read_seconds.count(operation="history", backend=metrics.backend) >= 1

    def test_memory_reports_the_bytes_it_folded(self, session, metrics):
        session.commit(_a_record())
        session.memory()
        assert metrics.read_bytes_total.value(operation="memory") > 0

    def test_every_console_read_belongs_to_a_declared_family(self):
        """Drift guard: the console routes describe themselves in prose, and the classifier maps
        that prose onto the bounded label. A route whose description stops matching would
        otherwise quietly become ``other``."""
        source = (_repo_root() / "core/rb2/src/rb2/serve/console_reads.py").read_text()
        descriptions = re.findall(r'what="([^"]+)"', source)
        assert descriptions, "the console read routes moved; this guard needs updating"
        for description in descriptions:
            family = obs.console_family(description)
            assert family != "other", f"{description!r} classifies as other"
            assert family in obs.READ_OPERATIONS

    def test_rows_are_counted_without_re_serialising_the_answer(self):
        assert obs.console_rows({"items": [1, 2, 3], "total": 99}) == 3
        assert obs.console_rows({"rows": [], "cursor": None}) == 0
        assert obs.console_rows({"installed": True}) is None
        assert obs.console_rows([1, 2]) == 2


# --- health -----------------------------------------------------------------------------------


class TestHealth:
    def test_the_three_failures_are_never_one_unhealthy(self, health):
        health.store_failed()
        assert health.readiness()["status"] == "store_unavailable"
        health.store_ok()
        health.provider_failed()
        assert health.readiness()["status"] == "provider_unavailable"
        health.provider_ok()
        health.capacity_exhausted()
        assert health.readiness()["status"] == "capacity_exhausted"

    def test_a_capacity_exhausted_host_is_still_live(self, health):
        health.capacity_exhausted()
        assert not health.readiness()["ready"]
        assert health.liveness()["live"] is True

    def test_a_store_failure_outranks_the_other_two(self, health):
        health.capacity_exhausted()
        health.provider_failed()
        health.store_failed()
        answer = health.readiness()
        assert answer["status"] == "store_unavailable"
        assert answer["components"]["capacity"]["status"] == "failed"
        assert answer["components"]["provider"]["status"] == "failed"

    def test_an_old_failure_with_nothing_since_degrades_rather_than_shedding_for_ever(self):
        clock = _Clock(1000.0)
        health = obs.reset_health(failure_ttl_s=30.0, clock=clock)
        health.provider_failed()
        assert not health.readiness()["ready"]
        clock.advance(31)
        answer = health.readiness()
        assert answer["ready"]
        assert answer["components"]["provider"]["status"] == "degraded"

    def test_a_probe_that_cannot_reach_the_store_is_the_answer(self, health):
        def broken():
            raise RuntimeError("no database")

        health.set_store_probe(broken)
        assert health.readiness()["status"] == "store_unavailable"

    def test_the_readiness_body_names_components_and_nothing_else(self, health):
        health.store_failed("store_unavailable")
        body = json.dumps(health.readiness())
        assert set(health.readiness()["components"]) == set(obs.COMPONENTS)
        for secret in SECRETS:
            assert secret not in body


# --- the surface --------------------------------------------------------------------------------


class TestRoutes:
    @pytest.fixture
    def client(self, monkeypatch):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from rb2.serve.observability import observability_router

        monkeypatch.delenv("RAGBITS_METRICS_OPEN", raising=False)
        app = FastAPI()
        app.include_router(observability_router())
        return TestClient(app)

    def test_metrics_are_launcher_only(self, client):
        assert client.get("/api/host/metrics").status_code == 401
        assert client.get("/api/host/metrics/snapshot").status_code == 401

    def test_readiness_is_open_and_says_which_component_failed(self, client, health):
        assert client.get("/api/host/readyz").status_code == 200
        health.store_failed()
        answer = client.get("/api/host/readyz")
        assert answer.status_code == 503
        assert answer.json()["status"] == "store_unavailable"
        assert answer.json()["components"]["provider"]["status"] == "ok"

    def test_liveness_survives_an_exhausted_budget(self, client, health):
        health.capacity_exhausted()
        assert client.get("/api/host/livez").status_code == 200
        assert client.get("/api/host/readyz").status_code == 503

    def test_an_open_deployment_serves_the_text_format(self, monkeypatch, metrics):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from rb2.serve.observability import TEXT_FORMAT, observability_router

        monkeypatch.setenv("RAGBITS_METRICS_OPEN", "1")
        app = FastAPI()
        app.include_router(observability_router())
        client = TestClient(app)
        metrics.commit_finished(outcome="committed", seconds=0.1)
        answer = client.get("/api/host/metrics")
        assert answer.status_code == 200
        assert answer.headers["content-type"].startswith(TEXT_FORMAT.split(";")[0])
        assert "ragbits_host_commits_total" in answer.text
        assert client.get("/api/host/metrics/snapshot").json()["metrics"]


# --- nothing identifying leaves -------------------------------------------------------------------


class TestNoSensitiveLabels:
    def test_a_whole_turn_s_worth_of_signals_names_nobody(self, db, session, metrics):
        """The end-to-end statement: admit, read, commit, retry, refuse — and then read the
        exposition back looking for every identifier the host held while doing it."""
        session.commit(_a_record())
        session.history()
        session.memory()
        session._authority.commit_pipeline = HostCommitPipeline(db, policy=Refusing())
        session.commit(_a_record(title="another"))
        text = metrics.render_prometheus()
        for secret in SECRETS:
            assert secret not in text, f"{secret!r} reached a metric"
        assert "travel" not in text, "the project is not a label either"
        assert json.dumps(metrics.snapshot()).count("alice") == 0

    def test_the_exposition_is_well_formed_even_for_a_hostile_value(self):
        """A value that would break the text format cannot get in — but if a later change let one
        through, it is escaped rather than corrupting every series after it."""
        serving = obs.HostMetrics()
        serving.read_served('quote"newline\n', seconds=0.01, rows=1)
        text = serving.render_prometheus()
        assert 'operation="other"' in text
        assert all(line.count('"') % 2 == 0 for line in text.splitlines() if "{" in line)


# --- helpers --------------------------------------------------------------------------------------


class _Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _repo_root():
    from pathlib import Path

    return Path(__file__).resolve().parents[1]


def _samples(metrics: obs.HostMetrics):
    for meta in metrics.snapshot()["metrics"].values():
        for sample in meta["samples"]:
            yield sample["name"], sample["labels"], sample["value"]


def _changed(diff: dict, name: str) -> list[dict]:
    assert name in diff["changed"], f"{name} did not change"
    return diff["changed"][name]


def _backend_name(db: Database) -> str:
    native = type(getattr(db, "_native", db)).__name__.lower()
    if "postgres" in native:
        return "postgres"
    return "sqlite" if "sqlite" in native else "redb"


def _a_conversation() -> dict:
    return {
        "sdk": "agui",
        "status": "active",
        "title": None,
        "provider_session_id": None,
        "user_id": "alice@example.com",
        "created_at": NOW,
        "updated_at": NOW,
        "metadata": None,
    }


def _a_record(**overrides) -> dict:
    record = {
        "events": [{"type": "TEXT_MESSAGE_CONTENT", "delta": "hello"}],
        "usage": {"input_tokens": 10, "output_tokens": 3},
        "llm_calls": [{"provider": "anthropic", "model": "claude-opus-5", "input_tokens": 10}],
        "provider": "anthropic",
        "model": "claude-opus-5",
        "channel": "web",
        "title": "a trip",
        "status": "completed",
        "user_text": "hi",
        "sdk": "agui",
        "memory": {
            "kind": "adapter_cut",
            "full": base64.b64encode(json.dumps([{"role": "user", "content": "hi"}]).encode()).decode(),
            "entries": [base64.b64encode(json.dumps([{"role": "user", "content": "hi"}]).encode()).decode()],
            "sdk": "agui",
            "version": "1",
            "base_seq": None,
        },
    }
    record.update(overrides)
    return record
