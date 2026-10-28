"""Literal keyword search over the prose of the conversations a caller may read.

Nothing is indexed and nothing is persisted: this extension declares no schema. A search is one
read snapshot over the core event log (``core/agui_events``) of a bounded window of the
caller's conversations — the same rows a replay renders — matched in Python. Two properties
make that the right shape rather than a stopgap:

* **Access is the runtime's, not this module's.** The list of conversations to scan comes from
  ``AgentRuntime.list_conversations``: what the caller owns, plus whatever the installed sharing
  extension appended through ``augment_conversation_list``. Search therefore reaches the
  conversations the sidebar lists, with the same access decision, and never a conversation it
  would have to authorize itself. Uninstall sharing and shared rows simply stop appearing. Rows
  an extension moved into a sidebar section are searched only when that section says
  ``searchable: true`` (ADR 0183); the rest are on the sidebar but out of search's reach.
* **Encryption is orthogonal.** A database whose records are codec-encrypted (ADR 0082) is
  decrypted by the same views a replay uses; this module never sees ciphertext.

Only *visible prose* is matched: the user's own message (the ``ragbits.user_message`` log
record) and the assistant's streamed text. Tool arguments, tool results and hidden context
blocks are not searched — a match there would surface content the timeline never showed.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from rb2.auth.tables import AUTH_SCHEMA, USERS
from rb2.history.tables import AGUI_EVENTS
from rb2.ext.record import AGUI_EVENTS, USER_MESSAGE_EVENT

#: The extension id — durable, spelled once (ADR 0020): the entry point, ``Extension.id`` and
#: the ``features`` key all read it. This extension owns no tables.
EXTENSION_ID = "search"

#: How many of the most recent conversations one search scans, and how many hits it returns.
DEFAULT_CONVERSATION_LIMIT = 100
DEFAULT_RESULT_LIMIT = 30

_SNIPPET_CHARS_BEFORE = 40
_SNIPPET_CHARS_AFTER = 120

# Inline markdown emphasis/code markers stripped before matching, so that "SQL" matches
# "**SQL**", "`SQL`", or even the mid-word "S**QL**". The panel strips the same set.
_FORMATTING_CHARS = frozenset("*_`~")


@dataclass(frozen=True)
class SearchHit:
    """The first match inside one conversation — a conversation appears once."""

    conversation_id: str
    title: str | None
    role: str
    snippet: str
    timestamp: str | None
    owned: bool


def normalize(text: str) -> tuple[str, list[int]]:
    """Lower-case ``text`` with inline markdown markers removed, plus ``index_map`` where
    ``index_map[i]`` is the position of the i-th normalized character in the original — what
    lets a match found in the normalized string be cut from the original, markdown intact."""
    normalized: list[str] = []
    index_map: list[int] = []
    for original_index, char in enumerate(text):
        if char in _FORMATTING_CHARS:
            continue
        lowered = char.lower()
        normalized.append(lowered)
        index_map.extend([original_index] * len(lowered))
    return "".join(normalized), index_map


def make_snippet(content: str, start: int, length: int) -> str:
    """A trimmed, whitespace-collapsed excerpt around a match."""
    lo = max(0, start - _SNIPPET_CHARS_BEFORE)
    hi = min(len(content), start + length + _SNIPPET_CHARS_AFTER)
    snippet = " ".join(content[lo:hi].split())
    if lo > 0:
        snippet = f"… {snippet}"
    if hi < len(content):
        snippet = f"{snippet} …"
    return snippet


def _messages(rows: list[tuple[tuple, dict]]) -> list[tuple[str, str, datetime | None]]:
    """The conversation's visible prose as ``(role, text, created_at)`` in log order: each
    user-message record whole, each assistant message reassembled from its content deltas."""
    ordered: dict[tuple[int, str, str], tuple[str, datetime | None]] = {}
    for _, row in rows:
        event = row.get("event") or {}
        if event.get("type") == "CUSTOM" and event.get("name") == USER_MESSAGE_EVENT:
            value = event.get("value") or {}
            role, message_id, content = "user", value.get("message_id"), value.get("content")
        elif event.get("type") == "TEXT_MESSAGE_CONTENT":
            role, message_id, content = "assistant", event.get("messageId"), event.get("delta")
        else:
            continue
        if not isinstance(content, str) or not isinstance(message_id, str):
            continue
        key = (int(row.get("turn_index", 0)), role, message_id)
        created = row.get("created_at")
        previous, stamp = ordered.get(key, ("", created if isinstance(created, datetime) else None))
        ordered[key] = (previous + content, stamp)
    return [(role, text, stamp) for (_, role, _), (text, stamp) in ordered.items()]


def first_match(rows: list[tuple[tuple, dict]], needle: str) -> tuple[str, str, datetime | None] | None:
    """``(role, snippet, created_at)`` of the first message containing ``needle`` (already
    normalized), or ``None``."""
    for role, text, stamp in _messages(rows):
        normalized, index_map = normalize(text)
        found = normalized.find(needle)
        if found < 0:
            continue
        start = index_map[found]
        end = index_map[found + len(needle) - 1] + 1
        return role, make_snippet(text, start, end - start), stamp
    return None


def searchable_rows(listing: dict[str, Any]) -> list[dict[str, Any]]:
    """The listing rows a search scans: the flat list, then the rows of every section that opted
    in with ``searchable: true``, in listing order. All of them came out of the same listing, so
    the access decision is the runtime's either way. A row a section copied rather than moved is
    scanned once."""
    rows = list(listing.get("conversations", ()))
    seen = {row["conversation_id"] for row in rows}
    for section in listing.get("sections", ()):
        if section.get("searchable") is not True:
            continue
        for row in section.get("conversations", ()):
            if row["conversation_id"] not in seen:
                seen.add(row["conversation_id"])
                rows.append(row)
    return rows


class ConversationSearch:
    def __init__(
        self,
        db: Database,
        *,
        conversation_limit: int = DEFAULT_CONVERSATION_LIMIT,
        result_limit: int = DEFAULT_RESULT_LIMIT,
    ) -> None:
        self.db = db
        self.conversation_limit = conversation_limit
        self.result_limit = result_limit

    async def search(self, tenant_id: str, query: str, conversations: list[dict[str, Any]]) -> list[SearchHit]:
        """One hit per matching conversation, in the order ``conversations`` came (the runtime
        lists them most recently active first). ``conversations`` are the caller's own listing
        rows — owned and shared — so access was decided before this is called."""
        needle, _ = normalize(query.strip())
        if not needle:
            return []
        window = conversations[: self.conversation_limit]
        return await self.db.aread(lambda view: self._search(view, tenant_id, needle, window))

    def _search(self, view: ReadView, tenant_id: str, needle: str, window: list[dict[str, Any]]) -> list[SearchHit]:
        hits: list[SearchHit] = []
        for summary in window:
            if len(hits) >= self.result_limit:
                break
            conversation_id = summary["conversation_id"]
            match = first_match(view.prefix(AGUI_EVENTS, tenant_id, conversation_id), needle)
            if match is None:
                continue
            role, snippet, stamp = match
            hits.append(
                SearchHit(
                    conversation_id=conversation_id,
                    title=summary.get("title"),
                    role=role,
                    snippet=snippet,
                    timestamp=stamp.isoformat() if stamp else None,
                    owned=bool(summary.get("owned", True)),
                )
            )
        return hits


__all__ = [
    "DEFAULT_CONVERSATION_LIMIT",
    "DEFAULT_RESULT_LIMIT",
    "EXTENSION_ID",
    "ConversationSearch",
    "SearchHit",
    "first_match",
    "make_snippet",
    "normalize",
    "searchable_rows",
]
