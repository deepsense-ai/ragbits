"""A small in-process metrics registry with **closed** label sets (ADR 0127 §7, T20).

Why this exists rather than a dependency: ragbits has no metrics facility and adding one to the
core wheel would put a client library in every deployment's dependency tree for the sake of six
counters. What a deployment actually needs from the framework is the *numbers* and a stable text
rendering of them; scraping, aggregation and alerting are the deployment's, and everything here is
plain data a bridge can copy into whatever the operator already runs.

**The point of this module is the bound, not the counters.** A metric label is a value that leaves
the host — into a scrape, a time series database, a dashboard shared with people who were never
authorized to read a conversation. ADR 0127 §7 salts the conversation and principal identifiers
precisely so they do not leave; a label carrying one would walk them straight out again, and a
metric with an unbounded label value is also the standard way to take a monitoring system down.
So a metric here cannot be declared without naming, per label, the **complete set of values it may
ever take**:

    commits = registry.counter(
        "ragbits_host_commits_total", "turn commits by outcome",
        labels={"outcome": ("committed", "refused", "failed", "unknown")},
    )
    commits.inc(outcome="committed")

A value outside that set is not recorded under a new series: it is folded into :data:`OTHER` and
logged once per metric, so a mistake at a call site costs one anonymous bucket instead of a
cardinality explosion or a leak. In :class:`MetricsRegistry` built with ``strict=True`` — which is
what the tests use — it raises :class:`UnboundedLabel` instead, so the mistake is a failing test
rather than a silent ``other``.

**Baselines.** :meth:`MetricsRegistry.snapshot` renders the whole registry as JSON-ready data and
:func:`compare` diffs two snapshots. That is the pre-cutover/post-cutover comparison the migration
needs (T29): capture a snapshot before the window, another after, and read the deltas — counters
and histogram counts as differences, gauges as their current value, because a gauge has no
meaningful difference across a restart.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field

logger = logging.getLogger("core.metrics")

#: Where a label value that is not in its declared set lands. One bucket, no identity, and a
#: series an operator can alert on: ``other`` appearing at all means a call site is wrong.
OTHER = "other"

#: The default histogram bounds, in seconds. Chosen for the two things this repo times — a commit
#: and a runtime start — so one set covers sub-millisecond bookkeeping and a minute-long boot.
DEFAULT_BUCKETS: tuple[float, ...] = (
    0.001,
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    30.0,
    60.0,
)


class UnboundedLabel(ValueError):
    """A label value outside the set the metric declared. Raised only by a strict registry."""


def _valid_name(name: str) -> bool:
    return bool(name) and (name[0].isalpha() or name[0] == "_") and all(ch.isalnum() or ch == "_" for ch in name)


@dataclass(frozen=True)
class LabelSpec:
    """One metric's labels and, per label, every value it may take.

    Ordered: the tuple order is the order labels are rendered in, so a series' identity does not
    depend on dictionary iteration.
    """

    allowed: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for label, values in self.allowed.items():
            if not _valid_name(label):
                raise ValueError(f"{label!r} is not a usable metric label name")
            if not values:
                raise ValueError(f"label {label!r} must declare the values it may take; an open label is refused")

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(self.allowed)

    def key(self, given: Mapping[str, str], *, metric: str, strict: bool) -> tuple[str, ...]:
        """The label values of one series, in declared order, each inside its declared set."""
        if set(given) != set(self.allowed):
            raise ValueError(f"metric {metric!r} takes labels {sorted(self.allowed)}; got {sorted(given)}")
        out: list[str] = []
        for label, values in self.allowed.items():
            value = given[label]
            if value in values:
                out.append(value)
                continue
            if strict:
                raise UnboundedLabel(
                    f"metric {metric!r} label {label}={value!r} is not one of its declared values {list(values)}"
                )
            logger.warning(
                "metric %s was given %s=%r, which is not one of its declared values; recording it as %r",
                metric,
                label,
                value,
                OTHER,
            )
            out.append(OTHER)
        return tuple(out)


class _Metric:
    """What every instrument shares: a name, help text, and a closed label spec."""

    kind = "untyped"

    def __init__(self, name: str, help_text: str, labels: LabelSpec, *, strict: bool) -> None:
        if not _valid_name(name):
            raise ValueError(f"{name!r} is not a usable metric name")
        self.name = name
        self.help_text = help_text
        self.labels = labels
        self._strict = strict
        self._lock = threading.Lock()

    def _key(self, given: Mapping[str, str]) -> tuple[str, ...]:
        return self.labels.key(given, metric=self.name, strict=self._strict)

    def samples(self) -> list[tuple[str, dict[str, str], float]]:  # pragma: no cover - overridden
        raise NotImplementedError


class Counter(_Metric):
    """A value that only goes up. Reset only by a process restart, which a scrape can see."""

    kind = "counter"

    def __init__(self, name: str, help_text: str, labels: LabelSpec, *, strict: bool) -> None:
        super().__init__(name, help_text, labels, strict=strict)
        self._values: dict[tuple[str, ...], float] = {}

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        if amount < 0:
            raise ValueError("a counter cannot decrease")
        key = self._key(labels)
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + amount

    def value(self, **labels: str) -> float:
        with self._lock:
            return self._values.get(self._key(labels), 0.0)

    def samples(self) -> list[tuple[str, dict[str, str], float]]:
        with self._lock:
            items = sorted(self._values.items())
        return [(self.name, dict(zip(self.labels.names, key)), value) for key, value in items]


class Gauge(_Metric):
    """A value that goes both ways: how many runtimes are idle, how many connections are lent."""

    kind = "gauge"

    def __init__(self, name: str, help_text: str, labels: LabelSpec, *, strict: bool) -> None:
        super().__init__(name, help_text, labels, strict=strict)
        self._values: dict[tuple[str, ...], float] = {}

    def set(self, value: float, **labels: str) -> None:
        key = self._key(labels)
        with self._lock:
            self._values[key] = float(value)

    def add(self, amount: float, **labels: str) -> None:
        key = self._key(labels)
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + amount

    def value(self, **labels: str) -> float:
        with self._lock:
            return self._values.get(self._key(labels), 0.0)

    def samples(self) -> list[tuple[str, dict[str, str], float]]:
        with self._lock:
            items = sorted(self._values.items())
        return [(self.name, dict(zip(self.labels.names, key)), value) for key, value in items]


class Histogram(_Metric):
    """Cumulative buckets, a sum and a count — the usual shape, so the text rendering is the
    usual one and a scraper needs to learn nothing new."""

    kind = "histogram"

    def __init__(
        self,
        name: str,
        help_text: str,
        labels: LabelSpec,
        *,
        buckets: Sequence[float] = DEFAULT_BUCKETS,
        strict: bool,
    ) -> None:
        super().__init__(name, help_text, labels, strict=strict)
        bounds = tuple(sorted(float(bound) for bound in buckets))
        if not bounds:
            raise ValueError("a histogram needs at least one bucket bound")
        self.bounds = bounds
        self._counts: dict[tuple[str, ...], list[float]] = {}
        self._sums: dict[tuple[str, ...], float] = {}
        self._totals: dict[tuple[str, ...], float] = {}

    def observe(self, value: float, **labels: str) -> None:
        key = self._key(labels)
        with self._lock:
            counts = self._counts.setdefault(key, [0.0] * (len(self.bounds) + 1))
            index = len(self.bounds)
            for position, bound in enumerate(self.bounds):
                if value <= bound:
                    index = position
                    break
            counts[index] += 1.0
            self._sums[key] = self._sums.get(key, 0.0) + float(value)
            self._totals[key] = self._totals.get(key, 0.0) + 1.0

    def count(self, **labels: str) -> float:
        with self._lock:
            return self._totals.get(self._key(labels), 0.0)

    def sum(self, **labels: str) -> float:
        with self._lock:
            return self._sums.get(self._key(labels), 0.0)

    @contextmanager
    def time(self, **labels: str) -> Iterator[None]:
        """Time a block and record it, however the block ends.

        Deliberately records on the failure path too: a commit that failed after four seconds is
        exactly the observation an operator is looking for, and dropping it would make the latency
        of a broken store look excellent.
        """
        started = time.perf_counter()
        try:
            yield
        finally:
            self.observe(time.perf_counter() - started, **labels)

    def samples(self) -> list[tuple[str, dict[str, str], float]]:
        with self._lock:
            keys = sorted(self._counts)
            counts = {key: list(self._counts[key]) for key in keys}
            sums = dict(self._sums)
            totals = dict(self._totals)
        out: list[tuple[str, dict[str, str], float]] = []
        for key in keys:
            base = dict(zip(self.labels.names, key))
            running = 0.0
            for position, bound in enumerate(self.bounds):
                running += counts[key][position]
                out.append((f"{self.name}_bucket", {**base, "le": _render_float(bound)}, running))
            running += counts[key][len(self.bounds)]
            out.append((f"{self.name}_bucket", {**base, "le": "+Inf"}, running))
            out.append((f"{self.name}_sum", dict(base), sums.get(key, 0.0)))
            out.append((f"{self.name}_count", dict(base), totals.get(key, 0.0)))
        return out


def _render_float(value: float) -> str:
    if value == math.inf:
        return "+Inf"
    rendered = repr(float(value))
    return rendered


class MetricsRegistry:
    """Every instrument of one process, and the two renderings of them.

    ``strict`` turns an undeclared label value into an exception rather than an ``other`` bucket.
    Tests use it; a serving process does not, because a metric must never be the reason a turn
    fails.
    """

    def __init__(self, *, strict: bool = False) -> None:
        self.strict = strict
        self._metrics: dict[str, _Metric] = {}
        self._lock = threading.Lock()

    # -- declaration -----------------------------------------------------------------------------

    def counter(self, name: str, help_text: str, *, labels: Mapping[str, Sequence[str]] | None = None) -> Counter:
        return self._declare(Counter(name, help_text, _spec(labels), strict=self.strict))

    def gauge(self, name: str, help_text: str, *, labels: Mapping[str, Sequence[str]] | None = None) -> Gauge:
        return self._declare(Gauge(name, help_text, _spec(labels), strict=self.strict))

    def histogram(
        self,
        name: str,
        help_text: str,
        *,
        labels: Mapping[str, Sequence[str]] | None = None,
        buckets: Sequence[float] = DEFAULT_BUCKETS,
    ) -> Histogram:
        return self._declare(Histogram(name, help_text, _spec(labels), buckets=buckets, strict=self.strict))

    def _declare(self, metric: _Metric) -> _Metric:
        with self._lock:
            existing = self._metrics.get(metric.name)
            if existing is not None:
                if type(existing) is not type(metric) or existing.labels.allowed != metric.labels.allowed:
                    raise ValueError(f"metric {metric.name!r} is already declared with a different shape")
                return existing
            self._metrics[metric.name] = metric
            return metric

    def names(self) -> list[str]:
        with self._lock:
            return sorted(self._metrics)

    # -- reading ---------------------------------------------------------------------------------

    def render_prometheus(self) -> str:
        """The text exposition format, which is what every collector in use can read."""
        lines: list[str] = []
        with self._lock:
            metrics = [self._metrics[name] for name in sorted(self._metrics)]
        for metric in metrics:
            lines.append(f"# HELP {metric.name} {metric.help_text}")
            lines.append(f"# TYPE {metric.name} {metric.kind}")
            for name, labels, value in metric.samples():
                lines.append(f"{name}{_render_labels(labels)} {_render_float(value)}")
        return "\n".join(lines) + "\n"

    def snapshot(self) -> dict:
        """The whole registry as JSON-ready data — a baseline to keep and diff later."""
        with self._lock:
            metrics = [self._metrics[name] for name in sorted(self._metrics)]
        out: dict = {"metrics": {}}
        for metric in metrics:
            out["metrics"][metric.name] = {
                "type": metric.kind,
                "help": metric.help_text,
                "labels": list(metric.labels.names),
                "samples": [
                    {"name": name, "labels": labels, "value": value} for name, labels, value in metric.samples()
                ],
            }
        return out


def _spec(labels: Mapping[str, Sequence[str]] | None) -> LabelSpec:
    return LabelSpec({name: tuple(values) for name, values in (labels or {}).items()})


def _render_labels(labels: Mapping[str, str]) -> str:
    if not labels:
        return ""
    body = ",".join(f'{name}="{_escape(value)}"' for name, value in labels.items())
    return "{" + body + "}"


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def compare(baseline: Mapping, current: Mapping) -> dict:
    """What changed between two :meth:`MetricsRegistry.snapshot` results.

    Counters and histogram counts/sums come back as **deltas**, gauges as their current value:
    a gauge is a level, and "idle runtimes went from 3 to 5" is the number an operator wants, not
    "+2 of something cumulative". A series present in only one of the two is reported with the
    missing side as zero, so a metric that first appeared after the cutover is visible rather than
    silently dropped.
    """
    before = _index(baseline)
    after = _index(current)
    kinds = {name: meta["type"] for name, meta in (current.get("metrics") or {}).items()}
    kinds.update({name: meta["type"] for name, meta in (baseline.get("metrics") or {}).items() if name not in kinds})
    out: dict = {"changed": {}, "only_in_baseline": [], "only_in_current": []}
    for key in sorted(set(before) | set(after)):
        metric_name, series = key
        old = before.get(key, 0.0)
        new = after.get(key, 0.0)
        if key not in after:
            out["only_in_baseline"].append({"name": metric_name, "labels": dict(series), "value": old})
            continue
        if key not in before:
            out["only_in_current"].append({"name": metric_name, "labels": dict(series), "value": new})
        gauge = kinds.get(metric_name.removesuffix("_bucket").removesuffix("_sum").removesuffix("_count")) == "gauge"
        change = new if gauge else new - old
        if change:
            out["changed"].setdefault(metric_name, []).append(
                {"labels": dict(series), "baseline": old, "current": new, "change": change}
            )
    return out


def _index(snapshot: Mapping) -> dict[tuple[str, tuple[tuple[str, str], ...]], float]:
    out: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
    for meta in (snapshot.get("metrics") or {}).values():
        for sample in meta.get("samples") or []:
            key = (sample["name"], tuple(sorted((sample.get("labels") or {}).items())))
            out[key] = float(sample["value"])
    return out
