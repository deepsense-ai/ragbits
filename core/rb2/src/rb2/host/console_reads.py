"""The console's reads, answered by the host over the authoritative record store (ADR 0127 §2).

Every console read the launcher used to answer from its aggregate copy — the analytics facts and
pulse (ADR 0022), the per-user usage behind the Access tab, the conversation index and transcript
(ADR 0231), the blobs a transcript links, the reports listing, and the operator's history-table
browser — has one operation here with the same answer shape, computed over the host's own record
instead of a replica. There is no second source of truth to keep fresh: a read is a snapshot of the
store the turn just committed to.

The rules the aggregate readers enforced travel with them:

- **Cross-tenant by design, narrowable by tenant.** A host serves one project; its console reads
  span every tenant of that project (ADR 0022) and take an optional exact ``tenant_id`` so a caller
  that has decided to scope may.
- **Filters run over the whole record, then the page is cut.** ``total`` describes the filtered set,
  so an operator on page three can tell whether there is a page four, and a window older than the
  newest page still finds its rows.
- **Content leaves a conversation in ways the row records.** A gravestone (``status="deleted"``,
  ADR 0041), a removal marker (``replay_removed_at``, ADR 0061), or nothing at all — and the
  transcript's ``content.state`` says which.
- **Blob access follows server-written links, never transcript text.** A blob is handed out only
  where ``core/conversation_blobs`` carries ``link: true`` for this conversation.
- **Unavailable is not empty.** A project with neither reporting table installed answers
  ``installed: false``; a record that cannot be decoded raises :class:`RecordUndecodable` rather
  than reading as an empty page.

Framework-free: takes a :class:`rb2.db.Database`, returns JSON-ready dictionaries. The serving
layer mounts these behind the launcher's signature (``rb2.serve.console_reads``), the launcher's
``host_reads.rs`` calls them, and the console keeps its contract.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from rb2.db import Database, ReadView, pack_key, prefix_range
from rb2.db.analytics import calculate, dumps, raw_rows, scan_pages

from rb2.auth.tables import AUTH_SCHEMA, USERS
from rb2.history import tables
from rb2.history.blobs import BLOB_SCHEME
from rb2.history.tables import AGUI_EVENTS, BLOBS, CONVERSATION_BLOBS, CONVERSATIONS, LLM_CALLS, TURNS

logger = logging.getLogger("rb2.host.console_reads")

#: The version of this read surface, reported by :func:`capabilities` so a launcher can tell an
#: image that serves it from one that does not, and a later shape from this one.
CONTRACT_VERSION = 1

#: What the payloads name as their source, where the aggregate readers said ``"aggregate"`` and
#: the relayed instance route said ``"instance"``: the console distinguishes the three.
SOURCE = "host"

# --- analytics ---------------------------------------------------------------------------------

#: Fact rows returned when the caller names no limit — ``rb2.analytics.router.DEFAULT_LIMIT``.
DEFAULT_LIMIT = 10_000
#: The most any one request may ask for — ``rb2.analytics.router.MAX_LIMIT``.
MAX_LIMIT = 100_000
#: Wall-clock bound on one scan (``rb2.analytics.router.DEADLINE_SECONDS``).
DEADLINE_SECONDS = 10.0
#: Rows per storage page handed to the shared Rust scan.
SCAN_CHUNK_SIZE = 256

# --- the history-table browser -----------------------------------------------------------------

#: The tables the operator's browser may page through, by the name the console uses. A closed
#: list on purpose: the console names a history table, never an arbitrary namespace, and a table
#: absent from here is "unknown" rather than served (inventory §8, open item 2 — kept as a
#: privileged host inspection route).
BROWSABLE_TABLES: dict[str, Any] = {
    name: getattr(tables, name.upper())
    for name in (
        "conversations",
        "turns",
        "llm_calls",
        "agui_events",
        "messages",
        "blobs",
        "conversation_blobs",
        "claude_sessions",
        "memory_journal",
    )
}
#: ``tool_calls`` is a view over the event log: the ``TOOL_CALL_START`` rows of ``agui_events``.
BROWSABLE_TABLES["tool_calls"] = tables.AGUI_EVENTS
TABLE_PAGE_DEFAULT = 100
TABLE_PAGE_MAX = 200
#: A cursor is a stored key: at most this many components, each a string or an integer.
CURSOR_MAX_PARTS = 8

# --- conversations -----------------------------------------------------------------------------

#: Conversations returned by one page of the index when the caller names no size.
PAGE_DEFAULT = 50
#: The most one page may ask for. A page is drawn on a screen; past this it is a data export.
PAGE_MAX = 500

#: The conversation's content is here and complete.
STATE_READABLE = "readable"
#: Nothing to replay, and the record does not say a purge took it.
STATE_NO_CONTENT = "no-content"
#: A retention purge removed this conversation's replay and the row says so (ADR 0061).
STATE_PURGED = "purged"
#: Purged, and then spoken in again: the turns after the purge replay, the ones before are gone.
STATE_PARTIAL = "partial"
#: A gravestone: erased, on every copy (ADR 0041); the row stays so the id cannot be reused.
STATE_ERASED = "erased"

# --- reports -----------------------------------------------------------------------------------

#: The two extension tables the reports listing merges. Named here as strings, not imported: core
#: never imports an extension distribution (import-linter), and a table an installed extension
#: declared is discoverable by name in the store either way.
BUG_REPORTS_TABLE = "bugreports/bug_reports"
MESSAGE_FEEDBACK_TABLE = "feedback/message_feedback"

#: The project's own access directory, read the same way and for the same reason: an account id is
#: opaque by construction (ADR 0071), so a console showing `acct_2113d6…` under a column headed
#: "Owner" is showing the one thing about that person nobody can recognise. Only ever read to put a
#: name beside an id, and only when the caller asked (``owners``). The fallback only: an app whose
#: identity contributor publishes a ``UserDirectory`` is named through that instead, by the serve
#: route (ADR 0236) — the contributor's account ids need not be this table's keys.
DIRECTORY_TABLE = "auth/users"
KIND_THUMBS_UP = "thumbs-up"
KIND_THUMBS_DOWN = "thumbs-down"
KIND_RATING = "rating"
REPORTS_PAGE_DEFAULT = 50
REPORTS_PAGE_MAX = 500

_DIGEST = re.compile(r"^[0-9a-f]{64}$")


class RecordUndecodable(RuntimeError):
    """A stored value could not be decoded — the codec refused it, or the bytes are not a record.

    Raised instead of answering an empty page: a host opened with the wrong key must say so, or
    the console would report a project with no conversations. Carries the table that failed.
    """

    def __init__(self, table: str, cause: Exception) -> None:
        super().__init__(f"record in {table!r} could not be decoded: {cause}")
        self.table = table


class InvalidCursor(ValueError):
    """A browser cursor that is not a stored key of a browsable table."""


@dataclass(frozen=True)
class Window:
    """The date-and-hour window both listings filter by, in the reader's own calendar.

    The same control as the launcher's ``window.rs``: the dates bound which *days* count, the
    hours bound the time of day *within* each of them — "the 20th to the 22nd between 09:00 and
    17:00" is three working days. ``tz_offset_minutes`` is added to UTC to reach the caller's
    local time; a fixed offset, so a range across a daylight-saving change is off by an hour at
    one end, which the alternative (a timezone database to draw a table) is not worth.
    """

    from_day: str = ""
    to_day: str = ""
    from_hour: str = ""
    to_hour: str = ""
    tz_offset_minutes: int = 0

    @property
    def unbounded(self) -> bool:
        return not (self.from_day or self.to_day or self.from_hour or self.to_hour)

    def contains(self, at: datetime | None) -> bool:
        """Whether a timestamp falls inside the window. A row with no readable timestamp is
        outside every window rather than inside all of them."""
        if self.unbounded:
            return True
        if at is None:
            return False
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        local = at.astimezone(timezone.utc).replace(tzinfo=None) + timedelta(minutes=self.tz_offset_minutes)
        day = local.strftime("%Y-%m-%d")
        hour = local.strftime("%H:%M")
        if self.from_day and day < self.from_day:
            return False
        if self.to_day and day > self.to_day:
            return False
        if self.from_hour and hour < self.from_hour:
            return False
        return not (self.to_hour and hour > self.to_hour)


@dataclass(frozen=True)
class ListQuery:
    """What the caller wants out of the conversation index: which rows, and which slice."""

    #: Matched case-insensitively against the conversation id, its title and its owner.
    search: str = ""
    window: Window = field(default_factory=Window)
    #: An exact tenant, or ``None`` for every tenant of the project.
    tenant_id: str | None = None
    offset: int = 0
    limit: int = PAGE_DEFAULT
    #: Whether to put the directory's name beside each row's owner id. Off by default, and the
    #: launcher turns it on only for a caller who may read the project's users: reading transcripts
    #: and knowing who the people are is two different authorities (ADR 0145). Off, a row carries
    #: the id it always carried, which is the honest answer rather than a blank.
    owners: bool = False


@dataclass(frozen=True)
class ReportQuery:
    """The reports listing's filters and page."""

    #: ``None`` is no kind filter; an empty list is a filter that matches nothing, which is what
    #: "no kind selected" says.
    kinds: Sequence[str] | None = None
    window: Window = field(default_factory=Window)
    tenant_id: str | None = None
    offset: int = 0
    limit: int = REPORTS_PAGE_DEFAULT


# ----------------------------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------------------------


def _iso(value: Any) -> Any:
    return value.isoformat() if isinstance(value, datetime) else value


def jsonable(value: Any) -> Any:
    """A stored value as JSON can carry it: datetimes as RFC 3339, bytes as their length only.

    Bytes are summarised, never shipped: a transcript event or a browsed row may embed an upload,
    and a console listing is not the blob route. The blob operation serves bytes on purpose.
    """
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, bytes | bytearray | memoryview):
        return {"binary_bytes": len(value)}
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [jsonable(item) for item in value]
    return value


def _decoding(table: str, read: Callable[[], Any]) -> Any:
    """Run one read, turning a codec refusal into :class:`RecordUndecodable`.

    The codec raises ``ValueError`` on a wrong key or a transplanted row and the msgpack layer
    raises on bytes that are not a record; both mean the same thing to the console — this host
    cannot read its own store — and neither should surface as a blank answer or a bare 500.
    """
    try:
        return read()
    except (ValueError, TypeError) as exc:
        raise RecordUndecodable(table, exc) from exc


def _tenant_bounds(tenant_id: str | None) -> tuple[bytes | None, bytes | None]:
    return prefix_range(tenant_id) if tenant_id is not None else (None, None)


def _all_rows(view: ReadView, table: Any, tenant_id: str | None) -> list[tuple[tuple, dict]]:
    lo, hi = _tenant_bounds(tenant_id)
    return view.range(table, lo=lo, hi=hi)


def _has_table(view: ReadView, name: str) -> bool:
    return name in view.tables()


# ----------------------------------------------------------------------------------------------
# Capabilities
# ----------------------------------------------------------------------------------------------

OPERATIONS = (
    "analytics.facts",
    "analytics.pulse",
    "analytics.users",
    "analytics.tables",
    "conversations.list",
    "conversations.read",
    "conversations.blob",
    "reports.list",
)


def capabilities(db: Database, *, agents: Sequence[str] | None = None) -> dict:
    """What this host answers, and the shape it answers in — the launcher's probe.

    Also the "knows project" question the aggregate readers asked (``analytics::knows_project``):
    a host that serves this surface holds the project's record, whether or not anyone has spoken
    in it yet, so the answer is the surface rather than a row count.
    """
    return {
        "contract": CONTRACT_VERSION,
        "source": SOURCE,
        "agents": sorted(agents) if agents is not None else None,
        "operations": list(OPERATIONS),
        "limits": {
            "facts": {"default": DEFAULT_LIMIT, "max": MAX_LIMIT, "deadline_seconds": DEADLINE_SECONDS},
            "tables": {"default": TABLE_PAGE_DEFAULT, "max": TABLE_PAGE_MAX, "names": sorted(BROWSABLE_TABLES)},
            "conversations": {"default": PAGE_DEFAULT, "max": PAGE_MAX},
            "reports": {"default": REPORTS_PAGE_DEFAULT, "max": REPORTS_PAGE_MAX},
        },
        "reports_installed": _reports_installed(db),
    }


def _reports_installed(db: Database) -> dict[str, bool]:
    with db.read() as view:
        names = set(view.tables())
    return {"bug_reports": BUG_REPORTS_TABLE in names, "message_feedback": MESSAGE_FEEDBACK_TABLE in names}


# ----------------------------------------------------------------------------------------------
# Analytics: facts, pulse, per-user usage
# ----------------------------------------------------------------------------------------------


def _scan(
    db: Database,
    *,
    agents: Sequence[str] | None,
    limit: int,
    tenant_id: str | None = None,
    cancelled: Callable[[], bool] | None = None,
    deadline_seconds: float | None = DEADLINE_SECONDS,
) -> dict:
    """One snapshot, in bounded pages, through the shared Rust scan (ADR 0077).

    The same reader ``rb2.analytics.scan`` drives, restated here without the extension so the
    host serves the read model whether or not the analytics distribution is installed. The
    payload is the facts shape the wheel builds; callers re-stamp ``scope``.
    """
    scan_tables = {"conversations": CONVERSATIONS, "turns": TURNS, "llm_calls": LLM_CALLS, "agui_events": AGUI_EVENTS}
    lo, hi = _tenant_bounds(tenant_id)

    def read() -> dict:
        with db.read() as view:

            def page(table: str, after_json: str, page_size: int) -> str:
                after = json.loads(after_json)
                lower = pack_key(*after) + b"\x00" if after is not None else lo
                rows = view.range(scan_tables[table], lo=lower, hi=hi, limit=page_size)
                return dumps(raw_rows(rows, table=table))

            return scan_pages(
                page,
                cancelled or (lambda: False),
                options={
                    "limit": max(limit, 0),
                    "deadline_seconds": deadline_seconds,
                    # ``None`` is "every agent this store holds"; a list is a filter, and an
                    # empty list filters everything out. The distinction is the scan's, and
                    # collapsing it here would make a caller that names no agents read nothing.
                    "agents": list(agents) if agents is not None else None,
                    "page_size": SCAN_CHUNK_SIZE,
                },
            )

    return _decoding("core/*", read)


def analytics_facts(
    db: Database,
    *,
    agents: Sequence[str] | None = None,
    limit: int = DEFAULT_LIMIT,
    tenant_id: str | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict:
    """Every analytics grain for the project: the payload ``/api/analytics/facts`` serves, from
    the host's store. ``scope.source`` says so; ``all_tenants`` is false when a tenant was named."""
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
    payload = _scan(db, agents=agents, limit=limit, tenant_id=tenant_id, cancelled=cancelled)
    # ``scope.agents`` stays what the scan put there — the agents actually *seen*, which is what
    # the panel offers as a facet. The filter the caller asked for is a different fact and gets
    # its own key rather than overwriting that one.
    payload["scope"].update(
        {
            "all_tenants": tenant_id is None,
            "tenant_id": tenant_id,
            "agents_requested": sorted(agents) if agents is not None else None,
            "limit": limit,
            "deadline_seconds": DEADLINE_SECONDS,
            "source": SOURCE,
        }
    )
    return payload


def analytics_pulse(
    db: Database,
    *,
    agents: Sequence[str] | None = None,
    now: datetime,
    tenant_id: str | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict:
    """The console card's rollup — same scan as the facts, folded to a payload small enough to
    poll (``rb2.analytics.pulse``)."""
    payload = _scan(db, agents=agents, limit=DEFAULT_LIMIT, tenant_id=tenant_id, cancelled=cancelled)
    pulse = calculate(
        "pulse", {"turns": payload["turns"], "totals": payload["totals"], "stats": payload["stats"], "now": now}
    )
    pulse["source"] = SOURCE
    return pulse


def analytics_users(
    db: Database,
    *,
    agents: Sequence[str] | None = None,
    now: datetime,
    tenant_id: str | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict:
    """Per-user usage for the Access tab: spend follows the turn's actor, ownership is its own
    measure, and turns nobody is attributed to sum under ``unattributed`` — the fold the launcher's
    ``users_payload`` applies, over host records."""
    payload = _scan(db, agents=agents, limit=DEFAULT_LIMIT, tenant_id=tenant_id, cancelled=cancelled)
    users = calculate(
        "users",
        {
            "conversations": payload["conversations"],
            "turns": payload["turns"],
            "stats": payload["stats"],
            "now": now,
        },
    )
    users["source"] = SOURCE
    return users


# ----------------------------------------------------------------------------------------------
# Analytics: the history-table browser
# ----------------------------------------------------------------------------------------------


def parse_cursor(after: str | None) -> tuple | None:
    """A browser cursor as the console sends it: a JSON list of the last row's key parts."""
    if after is None:
        return None
    if len(after) > 4096:
        raise InvalidCursor("cursor too long")
    try:
        cursor = json.loads(after)
    except ValueError as exc:
        raise InvalidCursor("cursor is not JSON") from exc
    if (
        not isinstance(cursor, list)
        or not 1 <= len(cursor) <= CURSOR_MAX_PARTS
        or any(type(part) not in (str, int) for part in cursor)
    ):
        raise InvalidCursor("cursor must be a list of 1-8 strings or integers")
    return tuple(cursor)


def browse_table(
    db: Database,
    table: str,
    *,
    after: tuple | None = None,
    limit: int = TABLE_PAGE_DEFAULT,
    tenant_id: str | None = None,
) -> dict | None:
    """One page of a history table in key order, or ``None`` for a table the browser does not
    know. ``next`` is the last key of a full page, to be handed back as ``after``."""
    physical = BROWSABLE_TABLES.get(table)
    if physical is None:
        return None
    if not 1 <= limit <= TABLE_PAGE_MAX:
        raise ValueError(f"limit must be between 1 and {TABLE_PAGE_MAX}")
    lo, hi = _tenant_bounds(tenant_id)
    lower = pack_key(*after) + b"\x00" if after is not None else lo

    def read() -> dict:
        with db.read() as view:
            rows = view.range(physical, lo=lower, hi=hi, limit=limit + 1)
        more = len(rows) > limit
        page = rows[:limit]
        next_key = page[-1][0] if more else None
        if table == "tool_calls":
            page = [(key, value) for key, value in page if value.get("event_type") == "TOOL_CALL_START"]
        return {
            "source": SOURCE,
            "table": table,
            "rows": [{"key": jsonable(list(key)), "value": jsonable(value)} for key, value in page],
            "next": jsonable(list(next_key)) if next_key is not None else None,
        }

    return _decoding(physical.full, read)


# ----------------------------------------------------------------------------------------------
# Conversations: index, transcript, blob
# ----------------------------------------------------------------------------------------------


def _content_state(row: dict) -> str:
    if row.get("status") == "deleted":
        return STATE_ERASED
    if row.get("replay_removed_at") is not None:
        return STATE_PURGED
    return STATE_READABLE


def _summary(tenant_id: str, conversation_id: str, row: dict) -> dict:
    """One row of the index — deliberately not the transcript."""
    return {
        "conversation_id": conversation_id,
        "tenant_id": tenant_id,
        "title": row.get("title"),
        "sdk": row.get("sdk"),
        # The channel the conversation was started through (`web`, `slack`; ADR 0034), stamped on
        # the row by the first turn. None on rows older than the field, and on a runner's.
        "channel": row.get("channel"),
        "status": row.get("status"),
        "user_id": row.get("user_id"),
        "agent_id": row.get("agent_id"),
        "created_at": _iso(row.get("created_at")),
        "updated_at": _iso(row.get("updated_at")),
        "content": _content_state(row),
    }


def _name_owners(view: ReadView, rows: Sequence[dict]) -> None:
    """Put the directory's name and address beside each row's owner id, in place.

    One point read per *distinct* owner on the page, not per row: a busy conversation list is
    mostly a handful of people, and reading the whole directory to name three of them is the scan
    this avoids. A project with no directory at all — no sign-in extension installed — names
    nobody and says so by leaving every row exactly as it was.

    Neither field is invented: a directory row may carry a name, an address, or neither, and what
    to show when it carries nothing is the console's decision, not this one's.
    """
    if not _has_table(view, DIRECTORY_TABLE):
        return
    named: dict[str, dict] = {}
    for row in rows:
        user_id = row.get("user_id")
        if not isinstance(user_id, str) or not user_id or user_id in named:
            continue
        account = view.get(DIRECTORY_TABLE, (user_id,))
        named[user_id] = account if isinstance(account, dict) else {}
    for row in rows:
        account = named.get(row.get("user_id") or "")
        if account:
            row["user_name"] = account.get("name")
            row["user_email"] = account.get("email")


def _matches(summary: dict, row: dict, query: ListQuery) -> bool:
    if query.search:
        needle = query.search.lower()
        haystacks = (summary.get("conversation_id"), summary.get("title"), summary.get("user_id"))
        if not any(isinstance(text, str) and needle in text.lower() for text in haystacks):
            return False
    return query.window.contains(row.get("updated_at"))


def list_conversations(db: Database, query: ListQuery) -> dict:
    """Every conversation of the project, newest activity first, filtered over the whole record and
    then cut to the page — the index behind the console's list (ADR 0231).

    An erased conversation is listed rather than hidden, marked ``erased`` with nothing behind it
    (ADR 0063); a purged one is marked ``purged``. ``total`` is the size of the filtered set.
    """
    if query.offset < 0:
        raise ValueError("offset must be nonnegative")
    limit = max(1, min(query.limit or PAGE_DEFAULT, PAGE_MAX))

    def read() -> list[tuple[dict, datetime | None]]:
        kept: list[tuple[dict, datetime | None]] = []
        with db.read() as view:
            for key, row in _all_rows(view, CONVERSATIONS, query.tenant_id):
                tenant_id, conversation_id = str(key[0]), str(key[1])
                summary = _summary(tenant_id, conversation_id, row)
                if _matches(summary, row, query):
                    updated = row.get("updated_at")
                    kept.append((summary, updated if isinstance(updated, datetime) else None))
        return kept

    rows = _decoding(CONVERSATIONS.full, read)
    # Keys sort by tenant, so the record's own order buries a busy tenant's oldest conversation
    # above a quiet tenant's newest. Last activity is the order an operator looks in.
    rows.sort(key=lambda item: (item[1] is None, item[1] or datetime.min.replace(tzinfo=timezone.utc)), reverse=True)
    total = len(rows)
    page = [summary for summary, _ in rows[query.offset : query.offset + limit]]
    if query.owners and page:
        # After the page is cut, never before: naming every row of a filtered record would be a
        # directory read per conversation the operator is not going to see.
        with db.read() as view:
            _name_owners(view, page)
    return {
        "conversations": page,
        "total": total,
        "offset": query.offset,
        "limit": limit,
        "tenant_id": query.tenant_id,
        "source": SOURCE,
    }


def fold_turns(event_rows: Sequence[dict]) -> list[dict]:
    """Stored events grouped into the replay shape ``AgentRuntime.read_conversation`` serves: one
    entry per ``turn_index`` in the order its turns first appear, the log-only user-message event
    lifted into ``user``, every other event exactly as it went over the wire."""
    turns: list[dict] = []
    by_index: dict[int, dict] = {}
    for event_row in event_rows:
        turn_index = event_row.get("turn_index", 0)
        turn = by_index.get(turn_index)
        if turn is None:
            turn = {"turn_index": turn_index, "user": None, "events": []}
            by_index[turn_index] = turn
            turns.append(turn)
        event = event_row.get("event")
        if not isinstance(event, dict):
            # Nothing downstream can replay it; dropped, as the analytics scan drops it.
            continue
        if event_row.get("event_type") == "CUSTOM" and event.get("name") == USER_MESSAGE_EVENT:
            turn["user"] = jsonable(event.get("value"))
        else:
            turn["events"].append(jsonable(event))
    return turns


def read_conversation(db: Database, tenant_id: str, conversation_id: str, *, owners: bool = False) -> dict | None:
    """One conversation's transcript as the console reads it, or ``None`` when the store holds no
    such row — an id the record has never seen is not an empty conversation.

    ``owned: false`` with ``permission: "read"`` is the channel's read-only render. ``annotations``
    is the conversation's stored annotation map, so a console that shows what a conversation was
    labelled needs no second lookup. ``agent`` and ``asset_base`` are the launcher's to add: the
    host does not know the project name it is registered under.

    ``owners`` names the owner from the directory, on the same terms the listing does (ADR 0145):
    a field the index carries and the transcript withholds is the same leak wearing one more click.
    """

    def read() -> dict | None:
        with db.read() as view:
            row = view.get(CONVERSATIONS, (tenant_id, conversation_id))
            if row is None:
                return None
            if row.get("status") == "deleted":
                return _transcript(tenant_id, conversation_id, row, [], STATE_ERASED)
            event_rows = [value for _, value in view.prefix(AGUI_EVENTS, tenant_id, conversation_id)]
        purged = row.get("replay_removed_at") is not None
        state = {
            (True, True): STATE_PURGED,
            (True, False): STATE_PARTIAL,
            (False, True): STATE_NO_CONTENT,
            (False, False): STATE_READABLE,
        }[(purged, not event_rows)]
        return _transcript(tenant_id, conversation_id, row, fold_turns(event_rows), state)

    payload = _decoding(AGUI_EVENTS.full, read)
    if payload is not None and owners:
        with db.read() as view:
            _name_owners(view, [payload])
    return payload


def _transcript(tenant_id: str, conversation_id: str, row: dict, turns: list[dict], state: str) -> dict:
    metadata = row.get("metadata")
    annotations = metadata.get("annotations") if isinstance(metadata, dict) else None
    return {
        "conversation_id": conversation_id,
        "tenant_id": tenant_id,
        "title": row.get("title"),
        "sdk": row.get("sdk"),
        "channel": row.get("channel"),
        "status": row.get("status"),
        "user_id": row.get("user_id"),
        "agent_id": row.get("agent_id"),
        "created_at": _iso(row.get("created_at")),
        "updated_at": _iso(row.get("updated_at")),
        "owned": False,
        "permission": "read",
        "turns": turns,
        "content": {
            "state": state,
            "removed_at": _iso(row.get("replay_removed_at")),
            "removal_reason": row.get("replay_removal_reason"),
        },
        "annotations": jsonable(annotations) if isinstance(annotations, dict) else None,
        "source": SOURCE,
    }


def blob_is_linked(view: ReadView, tenant_id: str, conversation_id: str, digest: str) -> bool:
    """Whether this conversation may hand out this blob: the record carries a server-written
    **link** for it, not merely a **mention** (which exists for GC and grants nothing)."""
    row = view.get(CONVERSATION_BLOBS, (tenant_id, conversation_id, f"{BLOB_SCHEME}{digest}"))
    return bool(row and row.get("link") is True)


def read_conversation_blob(db: Database, tenant_id: str, conversation_id: str, digest: str) -> tuple[bytes, str] | None:
    """The bytes and media type of one blob a conversation links, or ``None`` — for a blob this
    conversation never linked, a digest that is not one, and bytes the row does not hold, alike:
    a reader learns nothing about a digest they were not shown."""
    if not _DIGEST.match(digest):
        return None

    def read() -> tuple[bytes, str] | None:
        with db.read() as view:
            if not blob_is_linked(view, tenant_id, conversation_id, digest):
                return None
            row = view.get(BLOBS, (tenant_id, f"{BLOB_SCHEME}{digest}"))
        if row is None or row.get("data") is None:
            return None
        return bytes(row["data"]), str(row.get("media_type") or "application/octet-stream")

    return _decoding(BLOBS.full, read)


# ----------------------------------------------------------------------------------------------
# Reports: what users said about the answers they got
# ----------------------------------------------------------------------------------------------


def _report_row(tenant_id: str, key: tuple, value: dict) -> dict:
    """One filed report as the console reads it (``reports.rs::report``)."""
    report_id = key[1] if len(key) > 1 else 0
    return {
        "source": "report",
        "id": str(report_id),
        "tenant_id": tenant_id,
        "kind": value.get("kind"),
        "category": value.get("category"),
        "message_id": value.get("message_id"),
        "status": value.get("status"),
        "description": value.get("description"),
        "user_id": value.get("user_id"),
        "conversation_id": value.get("conversation_id"),
        # The filer's consent for a reviewer to read the conversation — a hint for the console's
        # link, never the gate (ADR 0231). An erasure forces it false and nulls the id with it.
        "include_conversation": value.get("include_conversation"),
        # How many messages the filer selected to share, 0 for the whole conversation (ADR 0180).
        # A count, not the ids: the console only has to say the share is partial, and a page holds
        # up to REPORTS_PAGE_MAX rows. A row filed before the field existed counts 0.
        "selected_message_count": len(value.get("message_ids") or []),
        # The conversation the reviewers were given in place of the source when messages were selected
        # (ADR 0185); None once the filer took it back, and for a report that never had one.
        "excerpt_conversation_id": value.get("excerpt_conversation_id"),
        "diagnostics": jsonable(value.get("diagnostics")),
        "created_at": _iso(value.get("created_at")),
        "updated_at": _iso(value.get("updated_at")),
    }


def _rating_row(tenant_id: str, key: tuple, value: dict) -> dict:
    """A rated message (``reports.rs::rating``): ``include_conversation`` is ``None`` because
    nobody was asked, and a rating has no triage lifecycle so ``status`` is ``None`` too."""
    conversation_id = str(key[1]) if len(key) > 1 else ""
    message_id = str(key[2]) if len(key) > 2 else ""
    rating = value.get("rating")
    kind = KIND_THUMBS_UP if rating == "up" else KIND_THUMBS_DOWN if rating == "down" else KIND_RATING
    return {
        "source": "rating",
        "id": f"{conversation_id}/{message_id}",
        "tenant_id": tenant_id,
        "kind": kind,
        "status": None,
        "description": value.get("comment"),
        "category": value.get("category"),
        "user_id": value.get("user_id"),
        "conversation_id": conversation_id,
        "message_id": message_id,
        "include_conversation": None,
        "selected_message_count": 0,
        "diagnostics": None,
        "created_at": _iso(value.get("created_at")),
        "updated_at": _iso(value.get("updated_at")),
    }


def _report_matches(row: dict, at: datetime | None, query: ReportQuery) -> bool:
    if query.kinds is not None and row.get("kind") not in set(query.kinds):
        return False
    return query.window.contains(at)


def list_reports(db: Database, query: ReportQuery) -> dict:
    """This project's reports and ratings as one listing, newest first, filtered and paged.

    ``installed`` is false when the store holds neither table: "nobody has filed anything" and
    "nothing here could receive a report" are different answers, and the launcher's notice for
    the second one needs to know which it got. One of the two missing is ordinary.
    """
    if query.offset < 0:
        raise ValueError("offset must be nonnegative")
    limit = max(1, min(query.limit or REPORTS_PAGE_DEFAULT, REPORTS_PAGE_MAX))

    def read() -> tuple[bool, list[tuple[dict, datetime | None]]]:
        kept: list[tuple[dict, datetime | None]] = []
        with db.read() as view:
            names = set(view.tables())
            installed = BUG_REPORTS_TABLE in names or MESSAGE_FEEDBACK_TABLE in names
            sources: list[tuple[str, Callable[[str, tuple, dict], dict]]] = []
            if BUG_REPORTS_TABLE in names:
                sources.append((BUG_REPORTS_TABLE, _report_row))
            if MESSAGE_FEEDBACK_TABLE in names:
                sources.append((MESSAGE_FEEDBACK_TABLE, _rating_row))
            for table, row_of in sources:
                for key, value in _all_rows(view, table, query.tenant_id):
                    row = row_of(str(key[0]), key, value)
                    at = value.get("created_at")
                    at = at if isinstance(at, datetime) else None
                    if _report_matches(row, at, query):
                        kept.append((row, at))
        return installed, kept

    installed, rows = _decoding("reports", read)
    rows.sort(key=lambda item: (item[1] is None, item[1] or datetime.min.replace(tzinfo=timezone.utc)), reverse=True)
    total = len(rows)
    page = [row for row, _ in rows[query.offset : query.offset + limit]]
    return {
        "reports": page,
        "total": total,
        "offset": query.offset,
        "limit": limit,
        "installed": installed,
        "tenant_id": query.tenant_id,
        "source": SOURCE,
    }
