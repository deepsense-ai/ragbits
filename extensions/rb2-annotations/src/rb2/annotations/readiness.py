"""The annotations module's readiness, as the Insights contract reads it (``ragbits.insights.v1`` §4).

Every Insights module adds an ``insights`` block to the describe answer it already serves; for
annotations that answer is ``GET /api/annotations/status`` (relayed verbatim by the launcher). The
block says one of three things, and only these three — ``disabled``, ``unauthorized`` and
``unavailable`` are the console shell's to derive, never a module's to report:

- ``unconfigured`` — no dimension is active: nothing declared in code, nothing configured, or
  everything configured is switched off or could not be built. The next action is adding one.
- ``no_data`` — dimensions are active but no conversation carries a label yet. The next action is
  previewing a dimension, which answers "does this classify at all" without waiting for traffic.
- ``ready`` — dimensions are active and at least one conversation is labelled.

Checks are one per dimension a turn classifies with (its **effective source**, declared or
configured, and taxonomy version in the label), plus one per configured dimension that is *not*
classifying — a failing classifier, a spec that could not be built, a name that lost to code. A
check is never about a label value or a conversation: the block is content-free like the labels.

Pure: the provider hands in what it knows, the route hands in what the database says. Kept apart
from :mod:`rb2.annotations.serve` so the decision is testable without a server, and free of any
``rb2.analytics`` import — that package depends on this one, not the other way round, so the
contract name is spelled here rather than imported.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

#: The Insights contract this block conforms to (``rb2.analytics.insights.CONTRACT``).
CONTRACT = "ragbits.insights.v1"

#: The console route and permission the next action needs (``launcher/console/src/routes.ts``,
#: ``admin:annotations:manage`` from this extension's own console permissions).
ROUTE = "annotations"
MANAGE = "admin:annotations:manage"

Source = Literal["declared", "configured"]

#: Probe states that mean "this dimension is not classifying". ``idle`` is not among them: it is a
#: dimension nobody has asked yet, which is a fact about traffic, not a fault.
NOT_CLASSIFYING = frozenset({"failing", "skipped", "unavailable", "shadowed"})


@dataclass(frozen=True)
class EffectiveDimension:
    """One dimension a turn classifies with, and where it came from."""

    name: str
    source: Source
    version: str
    phase: str
    labels: tuple[str, ...]

    def as_row(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "source": self.source,
            "version": self.version,
            "phase": self.phase,
            "labels": list(self.labels),
        }


@dataclass(frozen=True)
class Labelled:
    """What a bounded scan of the conversation table found.

    ``found`` — at least one live conversation carries a label. ``complete`` — the scan reached the
    end of the table, so ``found=False`` means *none*, not *none among the first ``scanned``*.
    """

    found: bool
    scanned: int
    complete: bool


@dataclass(frozen=True)
class Trouble:
    """A configured dimension that is not classifying, and the operator-facing reason."""

    name: str
    version: str
    state: str
    detail: str


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def readiness(
    effective: list[EffectiveDimension],
    troubles: list[Trouble],
    *,
    disabled: list[str],
    labelled: Labelled | None,
) -> dict[str, Any]:
    """The ``insights`` block for the annotations status answer.

    ``labelled`` is ``None`` when the database could not be asked (a bare router in a test, a server
    whose database is not open): the state is then ``no_data`` rather than a ``ready`` this module
    cannot vouch for, and the summary says the data was not checked.
    """
    checks: list[dict[str, Any]] = []
    # A shadowed trouble is about the configured dimension that lost the name, never about the
    # declared one a turn actually classifies with — so it never fails that dimension's check.
    failing = {trouble.name: trouble for trouble in troubles if trouble.state != "shadowed"}
    for dimension in effective:
        check: dict[str, Any] = {
            "id": f"dimension.{dimension.name}",
            "label": f"{dimension.name} ({dimension.source}, v{dimension.version})",
            "ok": dimension.name not in failing,
        }
        if dimension.name in failing:
            check["detail"] = failing[dimension.name].detail or failing[dimension.name].state
        checks.append(check)
    active = {dimension.name for dimension in effective}
    for trouble in troubles:
        if trouble.state == "shadowed":
            # Its own id: the declared dimension of the same name is healthy and keeps `dimension.*`.
            checks.append(
                {
                    "id": f"configured.{trouble.name}",
                    "label": f"{trouble.name} (configured, v{trouble.version}) — overridden by code",
                    "ok": False,
                    "detail": trouble.detail,
                }
            )
        elif trouble.name not in active:
            checks.append(
                {
                    "id": f"dimension.{trouble.name}",
                    "label": f"{trouble.name} (configured, v{trouble.version})",
                    "ok": False,
                    "detail": trouble.detail or trouble.state,
                }
            )

    off = f", {_plural(len(disabled), 'configured dimension')} switched off" if disabled else ""
    if not effective:
        return {
            "contract": CONTRACT,
            "state": "unconfigured",
            "summary": f"No dimension is active{off}",
            "checks": checks,
            "next_action": {"label": "Add a dimension", "route": ROUTE, "permission": MANAGE},
        }
    active_line = f"{_plural(len(effective), 'dimension')} active{off}"
    broken = sum(1 for check in checks if not check["ok"])
    fix = {"label": "Review failing dimensions", "route": ROUTE, "permission": MANAGE} if broken else None
    if labelled is not None and labelled.found:
        tail = f", {_plural(broken, 'failing')}" if broken else ""
        return {
            "contract": CONTRACT,
            "state": "ready",
            "summary": f"{active_line}{tail}",
            "checks": checks,
            "next_action": fix,
        }
    if labelled is None:
        tail = ", labelled conversations not checked"
    elif labelled.complete:
        tail = ", nothing classified yet"
    else:
        tail = f", nothing classified in the {labelled.scanned} conversations checked"
    return {
        "contract": CONTRACT,
        "state": "no_data",
        "summary": f"{active_line}{tail}",
        "checks": checks,
        "next_action": fix or {"label": "Preview a dimension", "route": ROUTE, "permission": MANAGE},
    }
