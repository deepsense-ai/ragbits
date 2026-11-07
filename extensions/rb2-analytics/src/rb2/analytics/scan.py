"""Read every project analytics grain from one embedded-database snapshot.

Conversations, turns, model calls and AG-UI events are merge-scanned in key order. The turn grain is
the single source for usage, cost, messages and duration; conversation rows and project totals fold
those turn facts rather than implementing the rules again.

That last one used to cost a prefix scan per conversation. Reading every turn once and building the
turn-time map in the same pass removes it: the map is a by-product of work already being done.

**Cost of a question here is a full project scan**, with a msgpack decode per row and no index — the
labels are opaque bytes inside a value field, and ADR 0014 is explicit that new access patterns pay
for their own index tables. Nothing is indexed yet, so every call reads every tenant in the project.
Hence the two bounds below, which are requirements rather than niceties: the constitution names a
batch or aggregation job among the flows that must have a deterministic teardown path, and redb has
no ``statement_timeout`` to fall back on. The keyspaces are merge-scanned in bounded chunks so
neither check sits behind an eager tenant-wide materialization.

- ``deadline`` / ``cancelled`` — checked between chunks and rows; a stopped run reports its reason
  and marks the summary incomplete.
- ``limit`` — caps total fact rows retained for the response. Only whole conversations are retained,
  so their turn, annotation and sub-agent detail stays complete. The scan continues streaming so the
  summary still describes the whole project when it completes.

Both are reported in :class:`ScanStats` rather than applied silently. A truncated table that says so
is useful; one that doesn't is a lie about the data.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from rb2.history.tables import AGUI_EVENTS, CONVERSATIONS, LLM_CALLS, TURNS
from rb2.db.analytics import dumps, raw_rows, scan_pages
from rb2.ext.record import AGUI_EVENTS, CONVERSATIONS, LLM_CALLS, TURNS

from ._bridge import decode_fact
from .conversations import ConversationFact, label_column
from .facts import Fact
from .turns import SpendFact, SubagentFact, SubagentRunFact, TurnFact

SCAN_CHUNK_SIZE = 256


@dataclass
class ScanStats:
    """What the scan covered, and what it had to leave out."""

    #: Conversations in the tenant when the scan completed; unknown after deadline/cancellation.
    total_conversations: int | None = None
    #: Conversations actually examined.
    scanned_conversations: int = 0
    #: Conversation rows retained for the response.
    returned_conversations: int = 0
    #: Rows retained across conversations, turns, annotations, subagents, sub-agent runs and spend.
    returned_rows: int = 0
    annotated_conversations: int = 0
    annotation_facts: int = 0
    returned_annotation_facts: int = 0
    #: Annotation facts whose timestamp is a stand-in (every ``seen_only`` row, and any dimension
    #: whose stamped turn has no row). Surfaced so a time series can exclude them knowingly.
    inexact_time_facts: int = 0
    #: ``True`` when returned rows hit ``limit`` or the scan itself stopped early.
    truncated: bool = False
    summary_complete: bool = True
    stop_reason: str | None = None

    def as_dict(self) -> dict:
        return {
            "total_conversations": self.total_conversations,
            "scanned_conversations": self.scanned_conversations,
            "returned_conversations": self.returned_conversations,
            "returned_rows": self.returned_rows,
            "annotated_conversations": self.annotated_conversations,
            "annotation_facts": self.annotation_facts,
            "returned_annotation_facts": self.returned_annotation_facts,
            "inexact_time_facts": self.inexact_time_facts,
            "truncated": self.truncated,
            "summary_complete": self.summary_complete,
            "stop_reason": self.stop_reason,
        }


@dataclass
class ScanResult:
    """All project fact tables, plus the dimension column set and scan coverage."""

    conversations: list[ConversationFact] = field(default_factory=list)
    turns: list[TurnFact] = field(default_factory=list)
    annotations: list[Fact] = field(default_factory=list)
    subagents: list[SubagentFact] = field(default_factory=list)
    #: One row per declared sub-agent run, with its outcome and duration (ADR 0251).
    subagent_runs: list[SubagentRunFact] = field(default_factory=list)
    spend: list[SpendFact] = field(default_factory=list)
    #: Every dimension seen anywhere in this scan, sorted. The conversation table's column set —
    #: passed to :meth:`ConversationFact.as_row` so every row carries every column.
    dimensions: tuple[str, ...] = ()
    summary: dict = field(default_factory=dict)
    totals: dict = field(default_factory=dict)
    stats: ScanStats = field(default_factory=ScanStats)


def scan(
    db: Database,
    tenant_id: str | None = None,
    *,
    agents: Sequence[str] | None = None,
    deadline_seconds: float | None = None,
    limit: int | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> ScanResult:
    """One redb snapshot, supplied in bounded pages to the shared Rust scan."""
    tables = {"conversations": CONVERSATIONS, "turns": TURNS, "llm_calls": LLM_CALLS, "agui_events": AGUI_EVENTS}
    lo, hi = prefix_range(tenant_id) if tenant_id is not None else (None, None)
    with db.read() as view:

        def page(table: str, after_json: str, page_size: int) -> str:
            after = json.loads(after_json)
            lower = pack_key(*after) + b"\x00" if after is not None else lo
            return dumps(raw_rows(view.range(tables[table], lo=lower, hi=hi, limit=page_size), table=table))

        payload = scan_pages(
            page,
            cancelled or (lambda: False),
            options={
                "limit": max(limit, 0) if limit is not None else None,
                "deadline_seconds": deadline_seconds,
                "agents": list(agents) if agents is not None else None,
                "page_size": SCAN_CHUNK_SIZE,
            },
        )
    conversations = []
    for row in payload["conversations"]:
        row["main_labels"] = {
            dimension: row[label_column(dimension)]
            for dimension in payload["dimensions"]
            if row[label_column(dimension)] is not None
        }
        conversations.append(decode_fact(ConversationFact, row))
    return ScanResult(
        conversations=conversations,
        turns=[decode_fact(TurnFact, row) for row in payload["turns"]],
        annotations=[decode_fact(Fact, row) for row in payload["annotations"]],
        subagents=[decode_fact(SubagentFact, row) for row in payload["subagents"]],
        subagent_runs=[decode_fact(SubagentRunFact, row) for row in payload["subagent_runs"]],
        spend=[decode_fact(SpendFact, row) for row in payload["spend"]],
        dimensions=tuple(payload["dimensions"]),
        summary=payload["summary"],
        totals=payload["totals"],
        stats=ScanStats(**payload["stats"]),
    )
