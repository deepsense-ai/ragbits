"""The conversation fact model: one flat row per conversation, carrying both what it was labelled
and what it cost.

This is the grain a pivot UI should open on, and the reason is arithmetic. :mod:`.facts` is one row
per *label*, which is the right grain for "which labels dominate" but the wrong one for money: a
conversation with three dimensions produces three or more rows there, so a ``SUM`` over its cost
would charge it three times. Spend, tokens and turns are attributes of the conversation, so they
live on a table with exactly one row per conversation — where every measure below is additive and a
pivot tool cannot be led into triple-counting by dragging a field into the wrong box.

What the two tables cost each other: this one keeps only each dimension's **primary** label, as its
own column (``ann_<dimension>``). That is enough for "cost by topic", which is the question the
money is here to answer. The secondary labels, the sticky ``seen`` history and the drift between
them need one row per label, and that is :mod:`.facts`.

**Rates ship as two numbers, never pre-divided.** ``latency_ms_total`` and ``latency_samples``
rather than a mean, so a pivot grouping by any field can compute ``SUM(total) / SUM(samples)`` and
get the correctly weighted answer. A stored per-conversation mean could only be averaged, and an
average of averages is wrong whenever the groups did different amounts of work — the mistake this
repo's pre-pivot statistics extension made on exactly this measure.

**An unpriced call is not a free call.** ``cost_usd`` is ``None`` when nothing in the conversation
could be priced at all, mirroring ``SUM``'s treatment of NULL in :mod:`rb2.history.aggregate`, and
``unpriced_calls`` stays beside it so a panel can say "$1.23 (+ 4 unpriced)" instead of implying the
unpriced ones cost nothing.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime

from rb2.db.analytics import calculate, calculation_row

from ._bridge import decode_fact
from .turns import TurnFact

#: Prefix for the per-dimension label columns. Namespaced because a dimension is developer-named and
#: could otherwise collide with a measure — a dimension called ``turns`` must not shadow the count.
LABEL_COLUMN_PREFIX = "ann_"


def label_column(dimension: str) -> str:
    """The column a dimension's primary label occupies on a conversation row."""
    return f"{LABEL_COLUMN_PREFIX}{dimension}"


@dataclass(frozen=True)
class ConversationFact:
    """One conversation: how it was labelled, how much work it was, and what it cost.

    Every integer and float below is **additive** — summing it across any grouping is correct. That
    is the whole point of this grain, and it is why the annotations here are collapsed to one column
    per dimension instead of one row per label.
    """

    # --- identity -------------------------------------------------------------------------------
    tenant_id: str
    conversation_id: str

    # --- attributes to slice by -----------------------------------------------------------------
    agent: str | None
    user_id: str | None
    status: str | None
    #: The provider, when the whole conversation used one. ``None`` when it used several (or none):
    #: naming a "dominant" provider would invent a fact, and ``providers`` below says how many.
    provider: str | None
    #: The model, on the same single-value-or-nothing rule as ``provider``.
    model: str | None
    created_at: datetime
    #: Latest turn start, or ``None`` for a conversation with no turns at all.
    last_activity_at: datetime | None
    duration_seconds: int

    # --- additive measures ----------------------------------------------------------------------
    turns: int
    failed_turns: int
    unharvested_turns: int
    user_messages: int
    assistant_messages: int
    messages: int
    tool_calls: int
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    total_tokens: int
    llm_calls: int
    billed_input_tokens: int
    billed_output_tokens: int
    billed_cached_tokens: int
    billed_cache_write_tokens: int
    priced_calls: int
    unpriced_calls: int
    #: Summed USD over priced calls; ``None`` when nothing here was priceable.
    cost_usd: float | None
    #: Latency numerator and denominator, kept apart on purpose — see the module docstring.
    latency_ms_total: int
    latency_samples: int
    max_latency_ms: int | None
    providers: int
    models: int

    # --- annotation shape (counts; the labels themselves are columns) ----------------------------
    #: Dimensions this conversation carries at all.
    dimensions: int
    #: Labels it carries now, across every dimension — ``main`` plus ``additional``.
    labels: int
    #: Labels it carried at some earlier turn and no longer does (the sticky ``seen`` remainder).
    dropped_labels: int
    annotated: int

    #: ``{dimension: primary label}``. Flattened into ``ann_<dimension>`` columns by :meth:`as_row`,
    #: never emitted as a nested object — a pivot engine cannot group by a field inside a map.
    main_labels: dict[str, str] = field(default_factory=dict)

    def as_row(self, *, dimensions: tuple[str, ...] = ()) -> dict:
        """A JSON-ready flat row.

        ``dimensions`` is the full column set the table should have — every dimension seen anywhere
        in the export, not just this conversation's. Passing it fills the absent ones with ``None``
        so every row has the same keys: a columnar engine infers its schema from the rows it is
        given, and a ragged first row would drop the missing columns for the whole table.
        """
        row = asdict(self)
        del row["main_labels"]
        row["created_at"] = self.created_at.isoformat()
        row["last_activity_at"] = self.last_activity_at.isoformat() if self.last_activity_at else None
        for dimension in dimensions or tuple(self.main_labels):
            row[label_column(dimension)] = self.main_labels.get(dimension)
        return row


def conversation_fact(
    *,
    tenant_id: str,
    conversation_id: str,
    conversation: dict,
    turns: list[TurnFact],
) -> ConversationFact:
    """Fold turn facts through the shared Rust calculation module.

    Naive fact dates mean UTC; aware dates retain their offsets. Returned dates are aware.
    """
    row = calculate(
        "conversation",
        {
            "tenant_id": tenant_id,
            "conversation_id": conversation_id,
            "conversation": calculation_row(conversation),
            "turns": [turn.as_row() for turn in turns],
        },
    )
    return decode_fact(ConversationFact, row)
