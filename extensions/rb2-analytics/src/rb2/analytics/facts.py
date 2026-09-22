"""The annotation fact model: one flat row per ``(conversation, dimension, label, role)``.

Annotations are stored as a nested map on the conversation row — ``core/conversations`` →
``metadata.annotations.<dimension>`` → ``{main, additional, seen, version, turn_index}`` (see
``rb2.annotations.merge_annotations``, the one definition of those semantics). That shape answers
"what is this conversation about" in one point lookup and nothing else: the labels are opaque
msgpack inside a value field, so no index can reach them, and the record carries no timestamp.

This module flattens that map into rows a cube can group by. Two decisions carry the design:

**The grain is one label, not one dimension.** A dimension holds a primary label (``main``), any
number of secondary ones (``additional``), and a sticky union of everything it ever carried
(``seen``). Those are three different populations, and conflating them is the easiest way to ship a
plausible wrong number — "ever touched *sensitive*" is strictly larger than "currently
*sensitive*", and the stored-shape docstring is explicit that policies must read ``seen``. So every
label becomes its own row, tagged with the :data:`ROLES` it plays. Filtering by role is then how a
caller *chooses* its population instead of inheriting one by accident.

**Time is derived from the turn, and its precision is recorded.** The record's ``turn_index`` names
the turn that last wrote the dimension, and ``core/turns`` is keyed by ``turn_index`` and carries
``created_at`` — so an annotation's time already exists and is reachable by lookup, retroactively,
without touching the annotation write path. But that time is only exact for the labels that turn
actually produced. A ``seen_only`` label was written by *some* earlier turn we can no longer
identify, because each turn overwrote the last. Those rows carry the same timestamp with
``time_exact=False`` rather than a silent guess: a caller charting a trend should filter them out,
and a caller measuring drift specifically wants them.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from datetime import datetime

from rb2.db.analytics import calculate, calculation_row

from ._bridge import decode_fact

#: A label's relationship to its dimension, in descending certainty.
#:
#: ``main`` and ``additional`` are what the conversation carries *now*, both written by the turn
#: named in ``turn_index``. ``seen_only`` is a label the dimension held at some earlier turn and no
#: longer does — recoverable only because ``seen`` is sticky, and never precisely datable.
ROLES = ("main", "additional", "seen_only")

CURRENT_ROLES = ("main", "additional")


@dataclass(frozen=True)
class Fact:
    """One label of one dimension of one conversation — the cube's grain.

    The ``conv_*`` and ``dim_*`` fields are attributes *of the conversation*, repeated on every row
    it produces. They are there to be filtered and grouped by, **never summed**: adding
    ``conv_turns`` across a conversation's rows multiplies it by the label count. This is exactly why
    spend does not live here — see :mod:`rb2.analytics.conversations`, whose grain is one row per
    conversation and where every measure is additive.
    """

    tenant_id: str
    conversation_id: str
    dimension: str
    label: str
    role: str
    version: str
    turn_index: int
    at: datetime
    #: ``False`` when ``at`` is the dimension's last-write time standing in for an unknown earlier
    #: turn (every ``seen_only`` row), or when no turn row could be found at all.
    time_exact: bool
    agent: str | None
    user_id: str | None
    conv_created_at: datetime
    conv_turns: int
    #: Labels the dimension carries now — ``main`` plus ``additional``.
    dim_label_count: int
    #: Size of the sticky ``seen`` union. Never smaller than ``dim_label_count``.
    dim_seen_count: int

    @property
    def is_current(self) -> bool:
        return self.role in CURRENT_ROLES

    def as_row(self) -> dict:
        """A JSON-ready row: datetimes as RFC 3339, booleans as 0/1.

        Booleans become integers because the consumers that matter — columnar engines and pivot
        UIs — treat a 0/1 column as both filterable and summable, while a JSON ``true`` arrives as
        a string dimension in some and a boolean in others.
        """
        row = asdict(self)
        row["at"] = self.at.isoformat()
        row["conv_created_at"] = self.conv_created_at.isoformat()
        row["time_exact"] = int(self.time_exact)
        row["is_current"] = int(self.is_current)
        return row


def labels_with_roles(record: dict) -> list[tuple[str, str]]:
    """Return each label once at its strongest role, using the shared calculation."""
    return [
        tuple(pair)
        for pair in calculate("labels", {key: record[key] for key in ("main", "additional", "seen") if key in record})
    ]


def facts_for_conversation(
    *,
    tenant_id: str,
    conversation_id: str,
    conversation: dict,
    turn_time: Callable[[int], datetime | None],
    conv_turns: int,
) -> Iterator[Fact]:
    """Resolve caller-owned turn times, then flatten annotations in the shared module.

    Naive fact dates mean UTC; aware dates retain their offsets. Returned dates are aware.
    """
    annotations = (conversation.get("metadata") or {}).get("annotations") or {}
    times = {}
    for record in annotations.values():
        if isinstance(record, dict) and labels_with_roles(record):
            index = record.get("turn_index")
            index = index if isinstance(index, int) else 0
            at = turn_time(index)
            if at is not None:
                times[index] = at
    for row in calculate(
        "annotations",
        {
            "tenant_id": tenant_id,
            "conversation_id": conversation_id,
            "conversation": calculation_row(conversation),
            "times": times,
            "conv_turns": conv_turns,
        },
    ):
        yield decode_fact(Fact, row)
