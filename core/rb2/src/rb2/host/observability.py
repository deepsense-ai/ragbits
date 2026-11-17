"""What the host lets an operator see about persistence and the runtime lifecycle (T20).

Three things live here, and they are three because an operator does three different things with
them:

* **the metrics** — one declared family per fact worth a dashboard: commit latency and outcome,
  the writer guard's wait, claim conflicts and claim-budget exhaustion, the rows and bytes a
  scoped read served, capability revalidation outcomes, host admission;
* **the store bridge** — :func:`install_store_observer`, which subscribes to
  :mod:`rb2.db.observe` and turns its events into those metrics, so the storage wheel keeps no
  monitoring opinion of its own;
* **the health model** — :class:`HostHealth`, which keeps *a store failure*, *a provider failure*
  and *capacity exhaustion* apart instead of collapsing them into one "unhealthy". They are three
  different pages for three different people: the first is a database incident, the second is the
  launcher or the execution provider, the third is a budget the deployment sized and can raise.

**Every label value on every metric here is drawn from a closed set** declared beside the metric
(:mod:`rb2.core.metrics`). That is not tidiness. ADR 0127 §7 salts conversation and principal
identifiers so they never leave the host; a metric label is a value that leaves the host, and a
label carrying a conversation id, a tenant name, a principal, an e-mail or a capability would walk
straight past that rule into a time series database and every dashboard built on it. So:

* no identifier is ever a label — not a conversation, a run, a principal, a tenant, a project or
  a scope key;
* the **generation** is not a label either, although it is bounded per scope: it grows without
  limit across a deployment's life, so generation is correlated through
  :data:`stale_generation`-style *counters* rather than by series;
* what a host *is* — its execution mode and its record backend — is a label, because there are
  three of the first and three of the second, and they are the axes a cutover is compared along.

**Baselines.** :func:`snapshot` and :func:`rb2.core.metrics.compare` are the pre-cutover and
post-cutover comparison (T29): take a snapshot before the maintenance window, another after the
new authority is serving, and read the deltas.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from rb2.core.metrics import DEFAULT_BUCKETS, MetricsRegistry, compare

logger = logging.getLogger("host.observability")

# --- the closed label vocabularies ---------------------------------------------------------------

#: The execution modes a host may run under (`[execution] mode`), plus the answer for a host that
#: has not been told (a legacy, instance-authority deployment).
MODES = ("pooled", "conversation", "user", "unknown")

#: The record backends. One series per backend is what makes "the same workload on PostgreSQL"
#: readable beside "the same workload on redb" across the cutover.
BACKENDS = ("redb", "sqlite", "postgres", "unknown")

#: How a turn commit ended, in the vocabulary of the durable ``commits`` row plus the two answers
#: that are not outcomes of a write: a conflict on a reused id, and a capability that went away
#: mid-turn. Every one of these tells the runtime something different to do next.
COMMIT_OUTCOMES = ("committed", "refused", "failed", "unknown", "conflict", "revoked", "unsupported")

#: Why a commit was refused. The pipeline's ``REFUSED_*`` reasons, plus ``none`` for a commit that
#: was not refused and ``other`` for a reason a later task adds without updating this list.
COMMIT_REASONS = (
    "none",
    "malformed_record",
    "identity_is_not_the_runtime_s_to_assert",
    "too_many_events",
    "persistence_policy_refused",
    "write_access_revoked",
    "conversation_erased",
    "conversation_belongs_to_another_user",
    "store_failure",
    "stale_generation",
    "commit_conflict",
    "other",
)

#: The commit's two phases, timed apart because they fail for different reasons and only one of
#: them holds the writer: ``prepare`` is redaction and the persistence policy with nothing open,
#: ``write`` is the single transaction, ``total`` is what the runtime waited.
COMMIT_PHASES = ("prepare", "write", "total")

#: The session service's operations (``rb2.host.session.OPERATIONS``) plus the console read
#: families. One closed list, because it is the label of every scoped-read series.
READ_OPERATIONS = (
    "history",
    "continuation",
    "memory",
    "commit_status",
    "files.get",
    "console.analytics",
    "console.conversations",
    "console.reports",
    "console.inspect",
    "other",
)

#: Why a revalidation refused — the wire codes of :mod:`rb2.host.errors`, which is what the
#: runtime branches on, so an operator sees the same distinctions the runtime does.
CAPABILITY_OUTCOMES = (
    "ok",
    "invalid",
    "expired",
    "revoked",
    "stale_generation",
    "not_permitted",
    "conversation_erased",
    "error",
)

#: How a host admission ended. ``admitted`` is a capability minted for a live run; the rest are
#: the ways a turn never started, and capacity is deliberately not an error.
ADMISSION_OUTCOMES = ("admitted", "conversation_busy", "capacity", "refused", "error")

#: The connection budgets T06 keeps apart, named the same way here.
POOLS = ("transaction", "claim")

#: How a conversation claim ended. ``busy`` is another turn in the same conversation — never a
#: capacity fact; ``budget_exhausted`` is the deployment being out of connections, which is.
CLAIM_OUTCOMES = ("granted", "busy", "budget_exhausted", "error")

#: The components a readiness answer distinguishes. This *is* the acceptance criterion: three
#: named failures rather than one flat "unhealthy".
COMPONENTS = ("store", "provider", "capacity")

#: Bucket bounds for byte counts a scoped read served — a page of events through to the file cap.
BYTE_BUCKETS = (1024.0, 8192.0, 65536.0, 524288.0, 4194304.0, 33554432.0)

#: Bucket bounds for row counts — a page, a scan, a whole project.
ROW_BUCKETS = (1.0, 10.0, 100.0, 500.0, 1000.0, 10000.0, 100000.0)


# --- the metrics ---------------------------------------------------------------------------------


class HostMetrics:
    """Every host metric, declared once, with the recording methods the call sites use.

    A call site says *what happened*, never *what to record*: ``metrics.commit_finished(...)``
    rather than four increments in the middle of the commit path. That is what keeps the
    instrumentation in the pipeline down to one line per outcome, and what makes the bounded label
    sets a property of this module instead of a rule every caller has to remember.
    """

    def __init__(
        self,
        registry: MetricsRegistry | None = None,
        *,
        mode: str = "unknown",
        backend: str = "unknown",
    ) -> None:
        self.registry = registry if registry is not None else MetricsRegistry()
        #: What this host is. Not a label — a host serves one mode against one backend, so it is
        #: attached to the series that compare across a cutover and nowhere else.
        self.mode = mode if mode in MODES else "unknown"
        self.backend = backend if backend in BACKENDS else "unknown"
        reg = self.registry

        # -- commits
        self.commit_seconds = reg.histogram(
            "ragbits_host_commit_seconds",
            "time a turn commit spent in each phase, by outcome",
            labels={"phase": COMMIT_PHASES, "outcome": COMMIT_OUTCOMES, "backend": BACKENDS},
        )
        self.commits = reg.counter(
            "ragbits_host_commits_total",
            "turn commits by durable outcome and, for a refusal, its recorded reason",
            labels={"outcome": COMMIT_OUTCOMES, "reason": COMMIT_REASONS, "backend": BACKENDS},
        )
        self.commit_events = reg.histogram(
            "ragbits_host_commit_events",
            "events written by one turn commit",
            labels={"outcome": COMMIT_OUTCOMES},
            buckets=ROW_BUCKETS,
        )
        # No extension label: extension ids are a deployment's own vocabulary, so there is no
        # closed set to declare. The log line the pipeline already writes names the extension;
        # this series says how often it happens at all.
        self.commit_retries = reg.counter(
            "ragbits_host_commit_retries_total",
            "commits answered from an already decided record; a runtime that lost an acknowledgement",
            labels={"outcome": COMMIT_OUTCOMES},
        )
        self.in_commit_over_budget = reg.counter(
            "ragbits_host_in_commit_over_budget_total",
            "extension in_commit hooks that held the turn transaction past its budget",
        )

        # -- capabilities and admission
        self.capability_checks = reg.counter(
            "ragbits_host_capability_checks_total",
            "capability revalidations by outcome; one per session operation",
            labels={"outcome": CAPABILITY_OUTCOMES, "mode": MODES},
        )
        self.stale_generations = reg.counter(
            "ragbits_host_stale_generation_total",
            "operations refused because the runtime was replaced; the generation itself is never a label",
            labels={"mode": MODES},
        )
        self.admissions = reg.counter(
            "ragbits_host_admissions_total",
            "host admissions by outcome",
            labels={"outcome": ADMISSION_OUTCOMES, "mode": MODES},
        )
        self.runs_live = reg.gauge(
            "ragbits_host_runs_live",
            "runs this host currently holds a claim for",
            labels={"mode": MODES},
        )

        # -- scoped reads
        self.read_seconds = reg.histogram(
            "ragbits_host_scoped_read_seconds",
            "time a scoped read took, by operation",
            labels={"operation": READ_OPERATIONS, "backend": BACKENDS},
        )
        self.read_rows = reg.histogram(
            "ragbits_host_scoped_read_rows",
            "rows one scoped read returned",
            labels={"operation": READ_OPERATIONS},
            buckets=ROW_BUCKETS,
        )
        self.read_bytes = reg.histogram(
            "ragbits_host_scoped_read_bytes",
            "bytes one scoped read returned, where the size is known without re-serialising it",
            labels={"operation": READ_OPERATIONS},
            buckets=BYTE_BUCKETS,
        )
        self.read_rows_total = reg.counter(
            "ragbits_host_scoped_read_rows_total",
            "rows served by scoped reads",
            labels={"operation": READ_OPERATIONS},
        )
        self.read_bytes_total = reg.counter(
            "ragbits_host_scoped_read_bytes_total",
            "bytes served by scoped reads",
            labels={"operation": READ_OPERATIONS},
        )
        self.read_failures = reg.counter(
            "ragbits_host_scoped_read_failures_total",
            "scoped reads that could not be served",
            labels={"operation": READ_OPERATIONS},
        )

        # -- the store, bridged from rb2.db.observe
        self.pool_wait_seconds = reg.histogram(
            "ragbits_store_pool_wait_seconds",
            "time a caller waited for a pooled connection",
            labels={"pool": POOLS, "outcome": ("acquired", "exhausted")},
        )
        self.pool_exhaustions = reg.counter(
            "ragbits_store_pool_exhaustions_total",
            "connection requests that gave up because the pool was fully lent out",
            labels={"pool": POOLS},
        )
        self.pool_connections = reg.gauge(
            "ragbits_store_connections",
            "connections this process holds, by pool and state",
            labels={"pool": POOLS, "state": ("total", "idle", "size")},
        )
        self.writer_guard_seconds = reg.histogram(
            "ragbits_store_writer_guard_seconds",
            "time a write transaction waited for the schema-wide writer guard",
            labels={"backend": BACKENDS},
        )
        self.claims = reg.counter(
            "ragbits_store_claims_total",
            "conversation claim attempts by outcome; a busy conversation is never a capacity fact",
            labels={"outcome": CLAIM_OUTCOMES, "backend": BACKENDS},
        )
        self.claim_sessions_discarded = reg.counter(
            "ragbits_store_claim_sessions_discarded_total",
            "claim sessions closed rather than returned to the pool",
            labels={"backend": BACKENDS},
        )
        self.transaction_seconds = reg.histogram(
            "ragbits_store_transaction_seconds",
            "time a record transaction was open",
            labels={"mode": ("read", "write"), "outcome": ("commit", "abort", "closed", "error"), "backend": BACKENDS},
        )
        self.store_failures = reg.counter(
            "ragbits_store_failures_total",
            "store operations that failed outright",
            labels={"operation": ("transaction", "claim", "read", "commit"), "backend": BACKENDS},
        )

        # -- the runtime lifecycle, as the host sees it. The launcher owns the authoritative
        # placement metrics (`launcher/ragbits/src/metrics.rs`); these are the host's own half: what
        # it asked for and what it got back.
        self.placements = reg.counter(
            "ragbits_host_placements_total",
            "runtime placements the host asked the launcher for, by answer",
            labels={"outcome": ("placed", "capacity", "not_ready", "unavailable", "refused", "error"), "mode": MODES},
        )
        self.dispatch_failures = reg.counter(
            "ragbits_host_dispatch_failures_total",
            "runtimes the host was given and could not use",
            labels={"mode": MODES},
        )

    # -- recording ---------------------------------------------------------------------------------

    def commit_finished(
        self,
        *,
        outcome: str,
        seconds: float,
        reason: str = "none",
        phase: str = "total",
        events: int | None = None,
    ) -> None:
        """One turn commit ended. The single call every commit path makes."""
        self.commit_seconds.observe(seconds, phase=phase, outcome=outcome, backend=self.backend)
        if phase == "total":
            self.commits.inc(outcome=outcome, reason=reason, backend=self.backend)
            if events is not None:
                self.commit_events.observe(events, outcome=outcome)

    @contextmanager
    def commit_phase(self, phase: str, *, outcome: str = "committed") -> Iterator[None]:
        """Time one commit phase. Records on the failure path too — a commit that failed after
        four seconds is exactly the observation an operator is looking for."""
        started = time.perf_counter()
        failed = False
        try:
            yield
        except BaseException:
            failed = True
            raise
        finally:
            self.commit_seconds.observe(
                time.perf_counter() - started,
                phase=phase,
                outcome="failed" if failed else outcome,
                backend=self.backend,
            )

    def commit_retried(self, outcome: str) -> None:
        """A commit answered from its own decided row — the lost-acknowledgement path. Counted
        apart from a commit, because it wrote nothing and a turn that is retried three times is
        one turn, not four."""
        self.commit_retries.inc(outcome=outcome)

    def capability_checked(self, outcome: str) -> None:
        self.capability_checks.inc(outcome=outcome, mode=self.mode)
        if outcome == "stale_generation":
            self.stale_generations.inc(mode=self.mode)

    def admitted(self, outcome: str) -> None:
        """One host admission ended. ``admitted`` also raises the live-run gauge, which
        :meth:`admission_released` lowers — the host's dispatch loop (T14) owns the other end,
        because it is what calls ``release_run``."""
        self.admissions.inc(outcome=outcome, mode=self.mode)
        if outcome == "admitted":
            self.runs_live.add(1, mode=self.mode)

    def admission_released(self) -> None:
        """A run's claim was released. Never goes below zero: a release for a run this process did
        not admit (a restarted host, a retried release) would otherwise make the gauge negative and
        the series useless."""
        if self.runs_live.value(mode=self.mode) > 0:
            self.runs_live.add(-1, mode=self.mode)

    def placement_answered(self, outcome: str) -> None:
        """What the launcher said to a placement request (ADR 0127 §6). The host's own half of the
        runtime lifecycle; the launcher's `ragbits_runtime_*` series are the authoritative ones."""
        self.placements.inc(outcome=outcome, mode=self.mode)

    def dispatch_failed(self) -> None:
        """A runtime the host was given and could not use — the fact that makes the launcher
        replace the scope under a new generation."""
        self.dispatch_failures.inc(mode=self.mode)

    def read_served(
        self,
        operation: str,
        *,
        seconds: float,
        rows: int | None = None,
        byte_size: int | None = None,
    ) -> None:
        """One scoped read answered. ``rows`` and ``byte_size`` are optional because not every
        read knows both cheaply, and re-serialising a project-wide scan to weigh it would cost
        more than the read."""
        self.read_seconds.observe(seconds, operation=operation, backend=self.backend)
        if rows is not None:
            self.read_rows.observe(rows, operation=operation)
            self.read_rows_total.inc(rows, operation=operation)
        if byte_size is not None:
            self.read_bytes.observe(byte_size, operation=operation)
            self.read_bytes_total.inc(byte_size, operation=operation)

    def read_bytes_served(self, operation: str, byte_size: int) -> None:
        """Bytes one scoped read put on the wire, recorded where they are already known.

        Kept apart from :meth:`read_served` so the byte count can be taken at the transport (where
        the serialised body exists anyway) while the row count and the latency are taken in the
        operation, without either one having to re-do the other's work.
        """
        self.read_bytes.observe(byte_size, operation=operation)
        self.read_bytes_total.inc(byte_size, operation=operation)

    def read_failed(self, operation: str) -> None:
        self.read_failures.inc(operation=operation)

    def snapshot(self) -> dict:
        """This host's whole registry, plus what it is — a baseline worth keeping (T29)."""
        from rb2.core.screening_metrics import SCREENING_METRICS

        result = {"mode": self.mode, "backend": self.backend, **self.registry.snapshot()}
        result["metrics"].update(SCREENING_METRICS.snapshot()["metrics"])
        return result

    def render_prometheus(self) -> str:
        from rb2.core.screening_metrics import SCREENING_METRICS

        return self.registry.render_prometheus() + SCREENING_METRICS.render_prometheus()


# --- the console read families -------------------------------------------------------------------

#: Which scoped-read family a console read belongs to, by the words the route already uses to
#: describe itself. Keyed on *keywords* rather than on the exact sentence so that rewording a log
#: message does not silently move a series; a description matching nothing lands in ``other``, and
#: the tests assert that every route the console serves matches something.
_CONSOLE_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("capability", "console.analytics"),
    ("analytics", "console.analytics"),
    ("usage", "console.analytics"),
    ("transcript", "console.conversations"),
    ("conversation", "console.conversations"),
    ("blob", "console.conversations"),
    ("report", "console.reports"),
    ("table", "console.inspect"),
    ("cursor", "console.inspect"),
)


def console_family(what: str) -> str:
    """The bounded read-operation label for one console read."""
    lowered = (what or "").lower()
    for keyword, family in _CONSOLE_KEYWORDS:
        if keyword in lowered:
            return family
    return "other"


def console_rows(result: Any) -> int | None:
    """How many rows a console read answered with, at the cost of one pass over the top level.

    Deliberately not a deep walk and deliberately not a re-serialisation: the console reads scan
    whole projects, and weighing the answer must not cost as much as producing it. A payload with
    no list in it (the capability probe, a single transcript) reports ``None`` rather than a
    misleading zero.
    """
    if isinstance(result, list):
        return len(result)
    if isinstance(result, Mapping):
        lengths = [len(value) for value in result.values() if isinstance(value, (list, tuple))]
        if lengths:
            return max(lengths)
    return None


# --- the process-wide instance ---------------------------------------------------------------------

_lock = threading.Lock()
_metrics: HostMetrics | None = None


def host_metrics() -> HostMetrics:
    """The host's metrics, created on first use.

    A module-level instance rather than an injected one, deliberately: the call sites are single
    lines inside other tasks' code paths (the commit pipeline, the session service, the console
    reads), and threading a registry through each of their constructors would be a far larger
    edit to files this task does not own. :func:`configure_metrics` is how a host says what it is,
    and :func:`reset_metrics` is how a test gets a clean one.
    """
    global _metrics
    with _lock:
        if _metrics is None:
            _metrics = HostMetrics()
        return _metrics


def configure_metrics(*, mode: str = "unknown", backend: str = "unknown", strict: bool = False) -> HostMetrics:
    """Name this host's execution mode and record backend, replacing whatever was there.

    Called once from the host lifespan, before anything is served. Replacing rather than mutating
    keeps a process from mixing two backends' series in one histogram if it is ever reconfigured.
    """
    global _metrics
    with _lock:
        _metrics = HostMetrics(MetricsRegistry(strict=strict), mode=mode, backend=backend)
        return _metrics


def reset_metrics(*, strict: bool = True) -> HostMetrics:
    """A clean registry — for tests, which use a strict one so an undeclared label value fails."""
    global _metrics
    with _lock:
        _metrics = HostMetrics(MetricsRegistry(strict=strict))
        return _metrics


def snapshot() -> dict:
    return host_metrics().snapshot()


def compare_snapshots(baseline: Mapping, current: Mapping) -> dict:
    """The pre-cutover/post-cutover diff (T29), with the two hosts' identities carried through."""
    diff = compare(baseline, current)
    diff["baseline_host"] = {"mode": baseline.get("mode"), "backend": baseline.get("backend")}
    diff["current_host"] = {"mode": current.get("mode"), "backend": current.get("backend")}
    return diff


# --- the bridge from rb2.db.observe -----------------------------------------------------------

#: How a read transaction's end is named. ``rb2.db`` reports a read that was closed as an abort
#: because that is what it does to the connection; for an operator the fact is "it closed", and
#: only an error is worth looking at.
_READ_OUTCOMES = {"commit": "closed", "abort": "closed", "error": "error"}


def install_store_observer(metrics: HostMetrics | None = None) -> Any:
    """Subscribe the host's metrics to the record store's events. Returns the unsubscribe.

    Called from the host lifespan once the database is open. Everything it records is already
    identifier-free at the source (:mod:`rb2.db.observe` emits no tenant, conversation or
    principal), so this function's whole job is to put each event on the right bounded series.
    """
    from rb2.db import observe

    target = metrics if metrics is not None else host_metrics()

    def watch(event: str, fields: Mapping[str, Any]) -> None:
        backend = str(fields.get("backend") or target.backend)
        if event == observe.POOL_ACQUIRE:
            pool = str(fields.get("pool") or "transaction")
            outcome = str(fields.get("outcome") or "acquired")
            target.pool_wait_seconds.observe(float(fields.get("wait_s") or 0.0), pool=pool, outcome=outcome)
            if outcome == "exhausted":
                target.pool_exhaustions.inc(pool=pool)
                target.store_failures.inc(operation="transaction", backend=backend)
        elif event == observe.POOL_STATE:
            pool = str(fields.get("pool") or "transaction")
            target.pool_connections.set(float(fields.get("total") or 0), pool=pool, state="total")
            target.pool_connections.set(float(fields.get("idle") or 0), pool=pool, state="idle")
            target.pool_connections.set(float(fields.get("size") or 0), pool=pool, state="size")
        elif event == observe.WRITE_GUARD:
            target.writer_guard_seconds.observe(float(fields.get("wait_s") or 0.0), backend=backend)
        elif event == observe.CLAIM_ATTEMPT:
            outcome = str(fields.get("outcome") or "error")
            target.claims.inc(outcome=outcome, backend=backend)
            if outcome == "error":
                target.store_failures.inc(operation="claim", backend=backend)
        elif event == observe.CLAIM_RELEASE:
            if not fields.get("reused", True):
                target.claim_sessions_discarded.inc(backend=backend)
        elif event == observe.TXN_FINISH:
            mode = str(fields.get("mode") or "read")
            outcome = str(fields.get("outcome") or "closed")
            if mode == "read":
                outcome = _READ_OUTCOMES.get(outcome, outcome)
            target.transaction_seconds.observe(
                float(fields.get("seconds") or 0.0), mode=mode, outcome=outcome, backend=backend
            )
            if outcome == "error":
                target.store_failures.inc(operation="transaction", backend=backend)

    return observe.add_observer(watch)


# --- health and readiness -------------------------------------------------------------------------


@dataclass
class ComponentState:
    """One named component's last verdict, and when it was reached."""

    status: str = "ok"
    reason: str = "ok"
    since: float = field(default_factory=time.time)
    failures: int = 0

    def as_wire(self) -> dict:
        return {"status": self.status, "reason": self.reason, "since": round(self.since, 3), "failures": self.failures}


#: How long a failure keeps a component out of readiness with nothing further heard. A host whose
#: store failed once and has served fine since is ready; one that failed twenty seconds ago and
#: has been asked nothing since is not, because "nobody asked" is not evidence of recovery.
DEFAULT_FAILURE_TTL_S = 30.0


class HostHealth:
    """Store failure, provider failure and capacity exhaustion, kept apart.

    Collapsing them is the failure mode this class exists to prevent: an operator paged for
    "unhealthy" cannot tell whether to look at the database, at the execution provider, or at a
    budget in the deployment's own configuration — and the three have different owners, different
    runbooks and different blast radii. A capacity-exhausted host is also *not* broken: it is
    doing exactly what it was configured to do, so it stays **live** and reports **not ready**,
    which sheds load without being restarted.

    The signals arrive from the paths that already know: :meth:`store_failed` from the record
    store, :meth:`provider_failed` from the placement handoff, :meth:`capacity_exhausted` from a
    claim budget or a connection pool. Recovery is a call too — a component is never assumed well
    because time passed, only because something succeeded (or because nothing failed for
    ``failure_ttl_s`` while the host went on serving).
    """

    def __init__(self, *, failure_ttl_s: float = DEFAULT_FAILURE_TTL_S, clock: Any = time.time) -> None:
        self.failure_ttl_s = failure_ttl_s
        self.clock = clock
        self._lock = threading.Lock()
        self._components: dict[str, ComponentState] = {name: ComponentState(since=clock()) for name in COMPONENTS}
        self._probe: Any = None

    # -- reporting

    def store_failed(self, reason: str = "store_unavailable") -> None:
        self._fail("store", reason)

    def store_ok(self) -> None:
        self._ok("store")

    def provider_failed(self, reason: str = "provider_unavailable") -> None:
        self._fail("provider", reason)

    def provider_ok(self) -> None:
        self._ok("provider")

    def capacity_exhausted(self, reason: str = "capacity_exhausted") -> None:
        self._fail("capacity", reason)

    def capacity_ok(self) -> None:
        self._ok("capacity")

    @property
    def has_store_probe(self) -> bool:
        """Whether something has given this model a way to check the store for itself."""
        return self._probe is not None

    def set_store_probe(self, probe: Any) -> None:
        """A callable that touches the store and raises if it cannot. Used by
        :meth:`readiness` so a host that has simply been idle still answers from evidence."""
        self._probe = probe

    def _fail(self, component: str, reason: str) -> None:
        with self._lock:
            state = self._components[component]
            if state.status == "ok":
                state.since = self.clock()
            state.status = "failed"
            state.reason = reason
            state.failures += 1

    def _ok(self, component: str) -> None:
        with self._lock:
            state = self._components[component]
            if state.status != "ok":
                state.since = self.clock()
            state.status = "ok"
            state.reason = "ok"

    # -- answering

    def readiness(self) -> dict:
        """The readiness answer: whether to send this host work, and if not, whose problem it is.

        ``status`` is one of ``ok``, ``store_unavailable``, ``provider_unavailable`` or
        ``capacity_exhausted`` — the component's own name, not a shared "unhealthy" — and the
        component table carries all three so a dashboard can show the other two as well.
        """
        if self._probe is not None:
            try:
                self._probe()
                self._ok("store")
            except Exception as exc:  # noqa: BLE001 — a failing probe *is* the answer
                logger.warning("the host readiness probe could not reach the record store: %s", exc)
                self._fail("store", "store_unavailable")
        now = self.clock()
        with self._lock:
            components = {name: state for name, state in self._components.items()}
            for state in components.values():
                if state.status == "failed" and now - state.since > self.failure_ttl_s:
                    # Stale: the failure is old and nothing has failed since. Degraded, not
                    # failed — enough to keep it on a dashboard, not enough to shed load forever.
                    state.status = "degraded"
            failed = [name for name, state in components.items() if state.status == "failed"]
        # Order is deliberate: a store failure is the one that makes every answer wrong, and a
        # capacity refusal is the one an operator can fix by raising a number.
        for name in COMPONENTS:
            if name in failed:
                status = {
                    "store": "store_unavailable",
                    "provider": "provider_unavailable",
                    "capacity": "capacity_exhausted",
                }[name]
                break
        else:
            status = "ok"
        return {
            "ready": status == "ok",
            "status": status,
            "components": {name: state.as_wire() for name, state in components.items()},
        }

    def liveness(self) -> dict:
        """Whether this process should keep running. A capacity-exhausted or provider-less host
        is alive: restarting it would drop live turns and fix nothing."""
        with self._lock:
            store = self._components["store"].status
        return {"live": True, "store": store}


_health: HostHealth | None = None


def host_health() -> HostHealth:
    """The process's health model, created on first use."""
    global _health
    with _lock:
        if _health is None:
            _health = HostHealth()
        return _health


def reset_health(**kwargs: Any) -> HostHealth:
    global _health
    with _lock:
        _health = HostHealth(**kwargs)
        return _health


def install_store_health(health: HostHealth | None = None) -> Any:
    """Let the record store's own events move the health model. Returns the unsubscribe.

    Kept apart from :func:`install_store_observer` because the two answer different questions and
    a deployment may want one without the other: metrics are a time series, readiness is a
    decision about whether to send this host a turn right now.
    """
    from rb2.db import observe

    target = health if health is not None else host_health()

    def watch(event: str, fields: Mapping[str, Any]) -> None:
        if event == observe.POOL_ACQUIRE and fields.get("outcome") == "exhausted":
            # Out of connections is capacity, not a broken store: the store is answering, there is
            # simply no room. Raising `pool_size` fixes it; restarting the host does not.
            target.capacity_exhausted()
        elif event == observe.POOL_ACQUIRE:
            target.capacity_ok()
            target.store_ok()
        elif event == observe.CLAIM_ATTEMPT:
            outcome = fields.get("outcome")
            if outcome == "budget_exhausted":
                target.capacity_exhausted("claim_budget_exhausted")
            elif outcome == "error":
                target.store_failed()
            elif outcome in ("granted", "busy"):
                # A busy conversation is a healthy store answering correctly.
                target.store_ok()
        elif event == observe.TXN_FINISH:
            if fields.get("outcome") == "error":
                target.store_failed()
            else:
                target.store_ok()

    return observe.add_observer(watch)


__all__ = [
    "BYTE_BUCKETS",
    "CAPABILITY_OUTCOMES",
    "CLAIM_OUTCOMES",
    "COMMIT_OUTCOMES",
    "COMMIT_PHASES",
    "COMMIT_REASONS",
    "COMPONENTS",
    "ComponentState",
    "DEFAULT_BUCKETS",
    "DEFAULT_FAILURE_TTL_S",
    "HostHealth",
    "HostMetrics",
    "MODES",
    "READ_OPERATIONS",
    "ROW_BUCKETS",
    "compare_snapshots",
    "console_family",
    "console_rows",
    "configure_metrics",
    "host_health",
    "host_metrics",
    "install_store_health",
    "install_store_observer",
    "reset_health",
    "reset_metrics",
    "snapshot",
]
