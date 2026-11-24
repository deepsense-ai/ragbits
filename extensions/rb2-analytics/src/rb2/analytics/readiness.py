"""The Analytics side of the Insights contract: the shipped Insights layout and the readiness block.

An application configures **which default panels a fresh dashboard opens with** —
``analytics(insights=InsightsLayout(panels=[...]))`` — and the console reads that preset from
discovery, where it orders the shipped panels before any operator saved a layout. The precedence
does not change: an operator's own layout, then this browser's legacy copy, then the project's
shared layout, then this shipped one. A preset is application configuration (ADR 0287 §1): the
console shows it and never stores a copy.

Discovery (``GET /api/analytics/datasets``) also answers the module's ``insights`` readiness block —
``{contract, state, summary, checks, next_action}`` (``contract/insights/v1.md`` §4). Analytics
reports ``ready`` when it has anything to show and ``unconfigured`` when it serves neither the
native read model nor a dataset; it never scans to decide, so discovery stays cheap.
``disabled``, ``unauthorized`` and ``unavailable`` are the console shell's to derive.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from .datasets import DATASET_ID, PANEL_ID, Dataset, DatasetDefinitionError
from .insights import CONTRACT, CONTRACTS, conformance

#: How many panel ids a preset may name: the launcher's layout store holds at most 50 panels.
MAX_PRESET_PANELS = 50

#: The quality datasets in the order the Insights area presents them, with the check label each
#: gets in the readiness block.
QUALITY_LABELS = {
    "evaluations.scores": "Online evaluation scores",
    "evaluations.batch_scores": "Batch evaluation scores",
    "feedback.conversation_ratings": "Conversation ratings",
    "simulations.runs": "Simulation runs",
}


def _is_panel_ref(ref: object) -> bool:
    """A native panel id (``conversation-pivot``) or a dataset panel (``evaluations.scores/pass-rate``)."""
    if not isinstance(ref, str):
        return False
    dataset, slash, panel = ref.rpartition("/")
    if not slash:
        return bool(PANEL_ID.fullmatch(ref))
    return bool(DATASET_ID.fullmatch(dataset)) and bool(PANEL_ID.fullmatch(panel))


@dataclass(frozen=True)
class InsightsLayout:
    """The shipped Insights layout: the default panels a fresh dashboard opens with, in order.

    ``panels`` names each by the id the console saves it under — a native panel's own id
    (``"conversation-pivot"``, ``"annotation-label-distribution"``) or ``"<dataset id>/<panel id>"``
    for a dataset's default panel (``"evaluations.scores/pass-rate"``). A named panel whose dataset
    is not served this time (its extension is off) is simply not drawn. ``rest=False`` leaves every
    unnamed default panel out; with the default ``True`` they follow, in their usual order.
    """

    panels: Sequence[str] = ()
    rest: bool = True
    title: str = field(default="Insights")

    def __post_init__(self) -> None:
        object.__setattr__(self, "panels", tuple(self.panels))

    def descriptor(self) -> dict[str, Any]:
        return {"title": self.title, "panels": list(self.panels), "rest": self.rest}


def validate_layout(layout: InsightsLayout | None, datasets: Sequence[Dataset]) -> InsightsLayout | None:
    """Check a preset against what the application declared. Raises :class:`DatasetDefinitionError`.

    A panel of a dataset this application declares must exist. A panel of a dataset it does not
    (a provided dataset whose extension may be off, or not installed here) is only checked for shape.
    """
    if layout is None:
        return None
    if not isinstance(layout, InsightsLayout):
        raise DatasetDefinitionError("insights must be an InsightsLayout")
    if not isinstance(layout.rest, bool):
        raise DatasetDefinitionError("insights rest must be a boolean")
    if not isinstance(layout.title, str) or not layout.title.strip() or len(layout.title) > 160:
        raise DatasetDefinitionError("insights title must be a string of at most 160 characters")
    if len(layout.panels) > MAX_PRESET_PANELS:
        raise DatasetDefinitionError(f"insights names at most {MAX_PRESET_PANELS} panels")
    if not layout.panels and not layout.rest:
        raise DatasetDefinitionError("insights with rest=False must name at least one panel")
    declared = {dataset.id: {panel.id for panel in dataset.panels} for dataset in datasets}
    seen: set[str] = set()
    for ref in layout.panels:
        if not _is_panel_ref(ref):
            raise DatasetDefinitionError(f"insights panel {ref!r} is not a panel id or '<dataset>/<panel>'")
        if ref in seen:
            raise DatasetDefinitionError(f"insights names panel {ref!r} twice")
        seen.add(ref)
        dataset, slash, panel = ref.rpartition("/")
        if slash and dataset in declared and panel not in declared[dataset]:
            raise DatasetDefinitionError(f"insights panel {ref!r}: dataset {dataset!r} declares no panel {panel!r}")
    return layout


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


_ORDER = {dataset_id: index for index, dataset_id in enumerate(QUALITY_LABELS)}


def readiness(datasets: Sequence[Dataset], *, native: bool, layout: InsightsLayout | None = None) -> dict[str, Any]:
    """The ``insights`` block of the discovery answer, over the datasets served *right now*.

    ``datasets`` is what discovery lists — a provided dataset whose extension is off is already
    gone, and contributes no check (``contract/insights/v1.md`` §1). A quality dataset that does not
    meet its contract fails its check, naming why; it is still served.
    """
    quality = sorted((d for d in datasets if d.id in CONTRACTS), key=lambda d: _ORDER.get(d.id, len(_ORDER)))
    others = [d for d in datasets if d.id not in CONTRACTS]
    checks: list[dict[str, Any]] = []
    for dataset in quality:
        problems = conformance(dataset)
        check: dict[str, Any] = {
            "id": f"dataset.{dataset.id}",
            "label": QUALITY_LABELS.get(dataset.id, dataset.title),
            "ok": not problems,
        }
        if problems:
            check["detail"] = "; ".join(problems)
        checks.append(check)
    panels = sum(len(dataset.panels) for dataset in datasets)
    if layout is not None and not layout.rest:
        panels = len(layout.panels)
    parts = []
    if native:
        parts.append("conversation analytics")
    if quality:
        parts.append(_plural(len(quality), "quality dataset"))
    if others:
        parts.append(_plural(len(others), "application dataset"))
    if not parts:
        return {
            "contract": CONTRACT,
            "state": "unconfigured",
            "summary": "No conversation analytics or datasets are served",
            "checks": checks,
            "next_action": None,
        }
    summary = ", ".join([*parts, _plural(panels, "default dataset panel")])
    if layout is not None:
        summary += f"; shipped layout: {layout.title}"
    return {
        "contract": CONTRACT,
        "state": "ready",
        # Capitalised like the contract's examples; the parts above stay lower-case for joining.
        "summary": re.sub(r"^[a-z]", lambda m: m.group().upper(), summary),
        "checks": checks,
        "next_action": None,
    }


__all__ = ["MAX_PRESET_PANELS", "QUALITY_LABELS", "InsightsLayout", "readiness", "validate_layout"]
