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
    """Split one stored dimension record into ``(label, role)`` pairs, order-preserving.

    Handles both shipped renderers — ``ranked_labels`` writes ``{main, additional}``, ``single_label``
    writes ``{main}`` alone — and tolerates a custom ``render`` that wrote neither, in which case
    every label is recovered from ``seen`` as ``seen_only``. A label is emitted exactly once, at its
    strongest role, so ``main`` also appearing in ``additional`` or ``seen`` cannot double-count it.
    """
    pairs: list[tuple[str, str]] = []
    claimed: set[str] = set()

    main = record.get("main")
    if isinstance(main, str) and main:
        pairs.append((main, "main"))
        claimed.add(main)

    for label in record.get("additional") or ():
        if isinstance(label, str) and label and label not in claimed:
            pairs.append((label, "additional"))
            claimed.add(label)

    for label in record.get("seen") or ():
        if isinstance(label, str) and label and label not in claimed:
            pairs.append((label, "seen_only"))
            claimed.add(label)

    return pairs


def facts_for_conversation(
    *,
    tenant_id: str,
    conversation_id: str,
    conversation: dict,
    turn_time: Callable[[int], datetime | None],
    conv_turns: int,
) -> Iterator[Fact]:
    """Flatten one conversation's annotations into facts.

    ``turn_time`` resolves a ``turn_index`` to that turn's start; it is injected rather than looked
    up here so this stays pure and testable without a database — the same seam
    ``rb2.annotations`` uses for its own store. When it returns ``None`` (no turn row for the
    stamped index) the conversation's own ``created_at`` stands in and every row from that dimension
    is marked ``time_exact=False``.

    Yields nothing for a conversation with no annotations, and for an erased gravestone — whose
    ``metadata`` is ``None`` by construction, which is how annotations die.
    """
    annotations = (conversation.get("metadata") or {}).get("annotations") or {}
    if not annotations:
        return

    conv_created_at = conversation["created_at"]
    agent = conversation.get("sdk")
    user_id = conversation.get("user_id")

    for dimension, record in sorted(annotations.items()):
        if not isinstance(record, dict):
            continue
        pairs = labels_with_roles(record)
        if not pairs:
            continue

        turn_index = record.get("turn_index")
        turn_index = turn_index if isinstance(turn_index, int) else 0
        at = turn_time(turn_index)
        dimension_time_exact = at is not None
        at = at or conv_created_at

        seen = record.get("seen") or ()
        dim_label_count = sum(1 for _, role in pairs if role in CURRENT_ROLES)

        for label, role in pairs:
            yield Fact(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                dimension=dimension,
                label=label,
                role=role,
                version=str(record.get("version") or ""),
                turn_index=turn_index,
                at=at,
                time_exact=dimension_time_exact and role in CURRENT_ROLES,
                agent=agent,
                user_id=user_id,
                conv_created_at=conv_created_at,
                conv_turns=conv_turns,
                dim_label_count=dim_label_count,
                dim_seen_count=len(seen),
            )
