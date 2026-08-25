"""Framework-gap plumbing shared by the newsletter example.

This example is an *executable spec* as much as a demo: the multi-agent research pipeline itself is
real Pydantic AI, but the four things a production version needs from the framework — a typed
cross-run profile store, scheduling with pipeline-grain idempotency, an eval harness, and enforced
per-run budgets — do not exist yet, and none is planned; the README names each gap. The stub modules
(``profile.py``, ``budget.py``, ``evals.py``) raise :class:`FrameworkGap` at exactly the points
where the framework would take over.

Callers that want to still see the pipeline run wrap those calls in :func:`degraded`, which catches
the gap, prints a loud banner naming the missing feature and what would close it, and lets the caller fall back
to an announced, in-process stand-in — never a silent fake.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from contextlib import contextmanager
from typing import TypeVar

T = TypeVar("T")


class FrameworkGap(NotImplementedError):
    """Raised by a stub to mark behavior that belongs in the framework, not this example.

    ``needs`` names the framework capability that would close the gap.
    """

    def __init__(self, feature: str, needs: str, detail: str = "") -> None:
        self.feature = feature
        self.needs = needs
        self.detail = detail
        super().__init__(f"{feature} — needs {needs}. {detail}".strip())


def announce(gap: FrameworkGap, *, fallback: str) -> None:
    """Print a one-time banner explaining the gap and what the example is doing instead."""
    print(
        f"\n  ┌─ FRAMEWORK GAP: {gap.feature}\n"
        f"  │  would be provided by {gap.needs}\n"
        f"  │  {gap.detail}\n"
        f"  └─ example fallback: {fallback}\n",
        file=sys.stderr,
    )


@contextmanager
def degraded(fallback: str):
    """Run a block that may hit a :class:`FrameworkGap`; announce it and swallow it if it does.

    Usage::

        with degraded(fallback="using an ephemeral in-memory profile"):
            profile = store.load(tenant, key)   # raises FrameworkGap today

    On a gap the block is abandoned after the banner prints; the caller is expected to have arranged
    its fallback (e.g. a default value assigned before the block, or in an ``else``-style follow-up).
    """
    try:
        yield
    except FrameworkGap as gap:
        announce(gap, fallback=fallback)


def with_fallback(fn: Callable[[], T], *, fallback_value: T, fallback_desc: str) -> T:
    """Call ``fn``; if it raises :class:`FrameworkGap`, announce and return ``fallback_value``."""
    try:
        return fn()
    except FrameworkGap as gap:
        announce(gap, fallback=fallback_desc)
        return fallback_value
