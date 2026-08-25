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

import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from itertools import groupby

from rb2.history.tables import AGUI_EVENTS, CONVERSATIONS, LLM_CALLS, TURNS
from rb2.db import Database, ReadView, TableRef, pack_key, prefix_range

from .aggregate import SummaryAccumulator
from .conversations import ConversationFact, conversation_fact
from .facts import Fact, facts_for_conversation
from .project import ProjectAccumulator
from .turns import SubagentFact, TurnFact, turn_facts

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
    #: Rows retained across conversations, turns, annotations and subagents.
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
    #: Every dimension seen anywhere in this scan, sorted. The conversation table's column set —
    #: passed to :meth:`ConversationFact.as_row` so every row carries every column.
    dimensions: tuple[str, ...] = ()
    summary: dict = field(default_factory=dict)
    totals: dict = field(default_factory=dict)
    stats: ScanStats = field(default_factory=ScanStats)


@dataclass
class _ScanControl:
    started: float
    deadline_seconds: float | None
    cancelled: Callable[[], bool] | None
    reason: str | None = None

    def stopped(self) -> bool:
        if self.reason is not None:
            return True
        if self.cancelled is not None and self.cancelled():
            self.reason = "cancelled"
        elif self.deadline_seconds is not None and time.monotonic() - self.started >= self.deadline_seconds:
            self.reason = "deadline"
        return self.reason is not None


def _rows(
    view: ReadView,
    table: TableRef,
    tenant_id: str | None,
    control: _ScanControl,
) -> Iterator[tuple[tuple, dict]]:
    """One tenant, or the whole project file, in bounded materialized chunks."""
    lo, hi = prefix_range(tenant_id) if tenant_id is not None else (None, None)
    while not control.stopped():
        chunk = view.range(table, lo=lo, hi=hi, limit=SCAN_CHUNK_SIZE)
        if not chunk:
            return
        for item in chunk:
            if control.stopped():
                return
            yield item
        # Native ranges include the lower bound. This invalid-but-ordered byte suffix excludes the
        # last complete key while retaining any later key.
        lo = pack_key(*chunk[-1][0]) + b"\x00"


ConversationKey = tuple[str, str]
GroupedRows = tuple[ConversationKey, list[tuple[tuple, dict]]]


def _groups(rows: Iterator[tuple[tuple, dict]]) -> Iterator[GroupedRows]:
    for conversation, group in groupby(rows, key=lambda item: (item[0][0], item[0][1])):
        yield conversation, list(group)


def _advance(
    current: GroupedRows | None,
    groups: Iterator[GroupedRows],
    conversation: ConversationKey,
) -> tuple[GroupedRows | None, list[tuple[tuple, dict]]]:
    while current is not None and current[0] < conversation:
        current = next(groups, None)
    if current is None or current[0] != conversation:
        return current, []
    rows = current[1]
    return next(groups, None), rows


def _turn_times(turn_rows: list[tuple[tuple, dict]]) -> dict[int, datetime]:
    """One conversation's ``turn_index -> earliest start`` map.

    A turn index can carry several rows — ``sub`` exists because the pre-pivot schema never
    constrained one row per turn — so the turn's start is the **earliest** of them.
    """
    times: dict[int, datetime] = {}
    for key, row in turn_rows:
        turn_index = key[2]
        created_at = row.get("created_at")
        if created_at is not None:
            known = times.get(turn_index)
            if known is None or created_at < known:
                times[turn_index] = created_at
    return times


def scan(
    db: Database,
    tenant_id: str | None = None,
    *,
    agents: Sequence[str] | None = None,
    deadline_seconds: float | None = None,
    limit: int | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> ScanResult:
    """One project snapshot. ``tenant_id=None`` intentionally covers every tenant."""
    result = ScanResult()
    control = _ScanControl(time.monotonic(), deadline_seconds, cancelled)
    annotation_summary = SummaryAccumulator(track_conversations=False)
    project = ProjectAccumulator()
    dimensions: set[str] = set()
    allowed_agents = frozenset(agents) if agents is not None else None
    retaining_rows = True
    row_limit_reached = False

    with db.read() as view:
        turn_groups = iter(_groups(_rows(view, TURNS, tenant_id, control)))
        call_groups = iter(_groups(_rows(view, LLM_CALLS, tenant_id, control)))
        event_groups = iter(_groups(_rows(view, AGUI_EVENTS, tenant_id, control)))
        current_turns = next(turn_groups, None)
        current_calls = next(call_groups, None)
        current_events = next(event_groups, None)

        for key, conversation in _rows(view, CONVERSATIONS, tenant_id, control):
            tenant, conversation_id = key[0], key[1]
            conversation_key = (tenant, conversation_id)
            current_turns, turn_rows = _advance(current_turns, turn_groups, conversation_key)
            current_calls, call_rows = _advance(current_calls, call_groups, conversation_key)
            current_events, event_rows = _advance(current_events, event_groups, conversation_key)
            if control.stopped():
                break
            agent = conversation.get("sdk")
            if not isinstance(agent, str) or (allowed_agents is not None and agent not in allowed_agents):
                continue

            turns, subagents = turn_facts(
                tenant_id=tenant,
                conversation_id=conversation_id,
                agent=agent,
                turn_rows=turn_rows,
                call_rows=call_rows,
                event_rows=event_rows,
            )
            times = _turn_times(turn_rows)
            conversation_row = conversation_fact(
                tenant_id=tenant,
                conversation_id=conversation_id,
                conversation=conversation,
                turns=turns,
            )
            project.add(conversation_row)

            result.stats.scanned_conversations += 1
            annotations = list(
                facts_for_conversation(
                    tenant_id=tenant,
                    conversation_id=conversation_id,
                    conversation=conversation,
                    turn_time=times.get,
                    conv_turns=len(turns),
                )
            )
            for annotation in annotations:
                annotation_summary.add(annotation)
                dimensions.add(annotation.dimension)
                result.stats.annotation_facts += 1
                result.stats.inexact_time_facts += int(not annotation.time_exact)

            result.stats.annotated_conversations += int(bool(annotations))
            conversation_rows = 1 + len(turns) + len(annotations) + len(subagents)
            keep = retaining_rows and (limit is None or result.stats.returned_rows + conversation_rows <= limit)
            if retaining_rows and not keep:
                retaining_rows = False
                row_limit_reached = True
            if keep:
                result.conversations.append(conversation_row)
                result.turns.extend(turns)
                result.annotations.extend(annotations)
                result.subagents.extend(subagents)
                result.stats.returned_conversations += 1
                result.stats.returned_annotation_facts += len(annotations)
                result.stats.returned_rows += conversation_rows

    result.stats.stop_reason = control.reason
    result.stats.summary_complete = control.reason is None
    if result.stats.summary_complete:
        result.stats.total_conversations = result.stats.scanned_conversations
    result.stats.truncated = row_limit_reached or not result.stats.summary_complete
    result.dimensions = tuple(sorted(dimensions))
    result.summary = annotation_summary.as_dict(
        total_conversations=result.stats.total_conversations,
        annotated_conversations=result.stats.annotated_conversations,
        complete=result.stats.summary_complete,
    )
    result.totals = project.as_dict(complete=result.stats.summary_complete)
    return result
