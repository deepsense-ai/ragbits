"""The task check: deterministic, and deliberately not a model judge.

:func:`expected_substring` is the check this version ships: a task is done when the target's reply
contains the task's ``expected`` text, compared case-insensitively (``str.casefold``) after
collapsing runs of whitespace on both sides. It is cheap, reproducible and explainable — the same
transcript always gets the same verdict — and it is literal: a paraphrase of the expected text does
not pass. A blank ``expected`` never passes (the request model already refuses one).
"""

from __future__ import annotations

from .model import SimulationTask


def _normalized(text: str) -> str:
    return " ".join(text.split()).casefold()


def expected_substring(task: SimulationTask, reply: str) -> bool:
    """``True`` when ``reply`` contains ``task.expected``, case- and whitespace-insensitively."""
    expected = _normalized(task.expected)
    if not expected:
        return False
    return expected in _normalized(reply)
