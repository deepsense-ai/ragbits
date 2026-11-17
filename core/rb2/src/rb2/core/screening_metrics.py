"""Counters for the two credential screens (tool results and the event log).

Kept out of :mod:`rb2.core.redaction` so the detector stays stdlib-only. A failure count above
zero means content went through unscreened: screening fails open, loudly.
"""

from __future__ import annotations

from .metrics import MetricsRegistry

SCREENING_METRICS = MetricsRegistry()
SCREENING_CHECKS = SCREENING_METRICS.counter(
    "ragbits_screening_checks_total",
    "Credential screening by boundary",
    labels={"boundary": ("tool", "history")},
)
SCREENING_FAILURES = SCREENING_METRICS.counter(
    "ragbits_screening_failures_total",
    "Credential detector failures; the content went through unscreened",
    labels={"boundary": ("tool", "history")},
)
