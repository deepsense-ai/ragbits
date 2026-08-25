"""Evaluation harness: LLM-as-judge scoring of summaries against their sources.

FRAMEWORK GAP — an evaluation harness: the writer's summaries must stay faithful to the papers they cite.
The honest way to know whether a model swap or a prompt edit regressed faithfulness is to score
generated summaries against their sources with an LLM judge and compare against a small golden set —
not to eyeball a few issues. That belongs in the framework as a reusable harness (judge + golden
dataset format + regression gate), distinct from the pytest suite.

None of it exists. ``judge_summary`` and ``run_regression`` below raise ``FrameworkGap``. The golden
dataset lives at ``golden/issues.jsonl`` as an illustration of the format such a harness would read.
If the framework ever ships an eval surface, this module is where the real judge and regression gate would be wired.
"""

from __future__ import annotations

import json
from pathlib import Path

from _gaps import FrameworkGap
from pydantic import BaseModel

_NEEDS = "an evaluation harness (LLM-as-judge over a golden set)"

GOLDEN = Path(__file__).parent / "golden" / "issues.jsonl"


class JudgeVerdict(BaseModel):
    """Structured, typed verdict a real judge would return — not a free-text blob."""

    faithful: bool
    coverage: float  # 0..1: how much of the source's key content the summary captures
    hallucinations: list[str]  # claims in the summary not supported by the source
    rationale: str


def load_golden() -> list[dict]:
    """Read the golden dataset (inputs + reference outputs). The format is real; the harness isn't."""
    if not GOLDEN.exists():
        return []
    return [json.loads(line) for line in GOLDEN.read_text().splitlines() if line.strip()]


def judge_summary(source: str, summary: str, *, criteria: str = "faithfulness") -> JudgeVerdict:
    """Score a generated summary against its source document with an LLM judge."""
    raise FrameworkGap(
        "LLM-as-judge scoring",
        _NEEDS,
        "No framework surface to run a judge model against a reference and return a typed verdict.",
    )


def run_regression(model: str) -> dict:
    """Run the judge across the golden set and flag drops below the recorded baseline."""
    raise FrameworkGap(
        "regression gate over a golden dataset",
        _NEEDS,
        f"Would score every case in {GOLDEN.name} for {model} and compare against a stored baseline.",
    )
