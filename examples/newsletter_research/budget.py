"""Per-run token/cost budget with graceful degradation.

FRAMEWORK GAP — enforced per-run budgets: the pipeline fans out one deep-read subagent per top candidate, so
cost scales with how many papers clear the relevance bar — an unlucky week could run up an unbounded
bill. The right behavior is a budget the orchestrator watches and *degrades against*: as it runs
low, deep-read fewer papers and shorten the issue rather than overspend or hard-fail mid-run.

The framework measures cost in fine detail (``llm_calls`` / ``turns`` tables, ``v_cost`` view,
``python -m rb2.history report``) but *enforces* nothing — there is no live guard that a run
can consult. So ``RunBudget`` below cannot read real spend; ``spend()``/``remaining()`` raise
``FrameworkGap`` and the orchestrator falls back to a fixed, un-enforced candidate cap. The
``degrade()`` decision is real and shows the shape of the intended behavior — it just has no live
budget to react to yet.
"""

from __future__ import annotations

from dataclasses import dataclass

from _gaps import FrameworkGap

_NEEDS = "orchestrator-enforced per-run token/cost budgets"

# Fallback used when there is no enforced budget: how many candidates we deep-read regardless of cost.
DEFAULT_MAX_DEEP_READS = 3


@dataclass
class RunBudget:
    """Intended per-run budget guard. Live spend accounting is a framework gap today."""

    limit_usd: float
    soft_threshold: float = 0.8  # fraction of the budget at which we start degrading

    def spend(self) -> float:
        """Live spend for this run so far, read from the billing-normalized usage accounting."""
        raise FrameworkGap(
            "live per-run cost accounting",
            _NEEDS,
            "Cost is only measured after the fact (v_cost); no live spend is exposed to a run.",
        )

    def remaining(self) -> float:
        """Budget still available. Would be ``limit_usd - spend()``."""
        raise FrameworkGap(
            "orchestrator-level budget enforcement",
            _NEEDS,
            "Nothing caps or aborts a run when a token/cost threshold is crossed.",
        )

    def deep_read_count(self, planned: int) -> int:
        """How many deep-reads to actually run given remaining budget.

        Real behavior: below the soft threshold, cut the fan-out; a hard ceiling would abort cleanly.
        This reads live spend via :meth:`remaining`, so it raises ``FrameworkGap`` today — the
        orchestrator catches it, announces the gap, and falls back to ``DEFAULT_MAX_DEEP_READS``.
        """
        frac_left = self.remaining() / self.limit_usd  # raises FrameworkGap
        if frac_left <= 0:
            return 0
        if frac_left < (1 - self.soft_threshold):
            return max(1, planned // 2)
        return planned
