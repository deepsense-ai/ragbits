"""Keyword search over the prose of the conversations a caller may read.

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

A query is a set of words: a message matches when it contains every one of them, in any order,
case-insensitively and ignoring inline markdown markers and dashes (``sha256`` finds ``SHA-256``).

Only *visible prose* is matched: the user's own message (the ``ragbits.user_message`` log
record) and the assistant's streamed text. Tool arguments, tool results and hidden context
blocks are not searched — a match there would surface content the timeline never showed.
"""

from __future__ import annotations

import re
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
# "**SQL**", "`SQL`", or even the mid-word "S**QL**"; dashes too, so that "sha256" matches
# "SHA-256" and "start parse end" matches "Start–Parse–End". The palette strips the same set.
_WHITESPACE = re.compile(r"\s+")

_IGNORED_CHARS = frozenset("*_`~-\u2010\u2013\u2014")


@dataclass(frozen=True)
class SearchHit:
    """The first match inside one conversation — a conversation appears once."""

    conversation_id: str
    title: str | None
    role: str
    #: The matched message — what the palette scrolls the opened conversation to.
    message_id: str
    #: Whether the caller wrote the matched message (always ``False`` for an assistant message).
    by_caller: bool
    #: Who wrote a matched user message the caller did not, where known: the recorded author of a
    #: write-shared turn, else the owner of a conversation shared with the caller.
    author_name: str | None
    snippet: str
    timestamp: str | None
    owned: bool


@dataclass(frozen=True)
class MessageMatch:
    """The first message of a conversation that holds every query term."""

    role: str
    message_id: str
    snippet: str
    created_at: datetime | None
    #: Who wrote a user message, as the log recorded it; ``None`` when not recorded (the owner).
    author_user_id: str | None = None
    author_name: str | None = None


def normalize(text: str) -> tuple[str, list[int]]:
    """Lower-case ``text`` with inline markdown markers and dashes removed, plus ``index_map`` where
    ``index_map[i]`` is the position of the i-th normalized character in the original — what
    lets a match found in the normalized string be cut from the original, markdown intact."""
    normalized: list[str] = []
    index_map: list[int] = []
    for original_index, char in enumerate(text):
        if char in _IGNORED_CHARS:
            continue
        lowered = char.lower()
        normalized.append(lowered)
        index_map.extend([original_index] * len(lowered))
    return "".join(normalized), index_map


def query_terms(query: str) -> list[str]:
    """The query's normalized words — each must occur in a matching message."""
    return normalize(query)[0].split()


def make_snippet(content: str, start: int, length: int) -> str:
    """A trimmed, whitespace-collapsed excerpt around a match, cut at word boundaries."""
    lo = max(0, start - _SNIPPET_CHARS_BEFORE)
    hi = min(len(content), start + length + _SNIPPET_CHARS_AFTER)
    # Never open or close on half a word: move each cut to the nearest whitespace that keeps the match.
    if lo > 0 and not content[lo - 1].isspace():
        space = _WHITESPACE.search(content, lo, start)
        lo = space.end() if space else lo
    if hi < len(content) and not content[hi].isspace():
        spaces = list(_WHITESPACE.finditer(content, start + length, hi))
        hi = spaces[-1].start() if spaces else hi
    snippet = " ".join(content[lo:hi].split())
    if lo > 0:
        snippet = f"… {snippet}"
    if hi < len(content):
        snippet = f"{snippet} …"
    return snippet


def _messages(rows: list[tuple[tuple, dict]]) -> list[tuple[str, str, str, datetime | None, dict]]:
    """The conversation's visible prose as ``(role, message_id, text, created_at, user_value)`` in log
    order: each user-message record whole (``user_value`` is its record, which names the author),
    each assistant message reassembled from its content deltas (``user_value`` empty)."""
    ordered: dict[tuple[int, str, str], tuple[str, datetime | None, dict]] = {}
    for _, row in rows:
        event = row.get("event") or {}
        if event.get("type") == "CUSTOM" and event.get("name") == USER_MESSAGE_EVENT:
            value = event.get("value") or {}
            role, message_id, content = "user", value.get("message_id"), value.get("content")
        elif event.get("type") == "TEXT_MESSAGE_CONTENT":
            value = {}
            role, message_id, content = "assistant", event.get("messageId"), event.get("delta")
        else:
            continue
        if not isinstance(content, str) or not isinstance(message_id, str):
            continue
        key = (int(row.get("turn_index", 0)), role, message_id)
        created = row.get("created_at")
        previous, stamp, _ = ordered.get(key, ("", created if isinstance(created, datetime) else None, value))
        ordered[key] = (previous + content, stamp, value)
    return [(role, message_id, text, stamp, value) for (_, role, message_id), (text, stamp, value) in ordered.items()]


def first_match(rows: list[tuple[tuple, dict]], terms: list[str]) -> MessageMatch | None:
    """The first message holding every one of ``terms`` (from :func:`query_terms`), its snippet
    centred on the earliest of them; ``None`` when no message holds them all."""
    for role, message_id, text, stamp, value in _messages(rows):
        normalized, index_map = normalize(text)
        found = [(normalized.find(term), term) for term in terms]
        if any(position < 0 for position, _ in found):
            continue
        position, term = min(found)
        start = index_map[position]
        end = index_map[position + len(term) - 1] + 1
        author_user_id, author_name = value.get("author_user_id"), value.get("author_name")
        return MessageMatch(
            role,
            message_id,
            make_snippet(text, start, end - start),
            stamp,
            author_user_id if isinstance(author_user_id, str) else None,
            author_name if isinstance(author_name, str) else None,
        )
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

    async def search(
        self, tenant_id: str, query: str, conversations: list[dict[str, Any]], caller_id: str | None = None
    ) -> list[SearchHit]:
        """One hit per matching conversation, in the order ``conversations`` came (the runtime
        lists them most recently active first). ``conversations`` are the caller's own listing
        rows — owned and shared — so access was decided before this is called. ``caller_id`` tells
        the caller's own messages from someone else's (:attr:`SearchHit.author_name`)."""
        terms = query_terms(query)
        if not terms:
            return []
        window = conversations[: self.conversation_limit]
        return await self.db.aread(lambda view: self._search(view, tenant_id, terms, window, caller_id))

    def _search(
        self,
        view: ReadView,
        tenant_id: str,
        terms: list[str],
        window: list[dict[str, Any]],
        caller_id: str | None,
    ) -> list[SearchHit]:
        hits: list[SearchHit] = []
        for summary in window:
            if len(hits) >= self.result_limit:
                break
            conversation_id = summary["conversation_id"]
            match = first_match(view.prefix(AGUI_EVENTS, tenant_id, conversation_id), terms)
            if match is None:
                continue
            hits.append(
                SearchHit(
                    conversation_id=conversation_id,
                    title=summary.get("title"),
                    role=match.role,
                    message_id=match.message_id,
                    **self._author(match, summary, caller_id),
                    snippet=match.snippet,
                    timestamp=match.created_at.isoformat() if match.created_at else None,
                    owned=bool(summary.get("owned", True)),
                )
            )
        return hits

    @staticmethod
    def _author(match: MessageMatch, summary: dict[str, Any], caller_id: str | None) -> dict[str, Any]:
        """``by_caller`` and ``author_name`` of a hit. A user record without an author predates write
        sharing, when only the owner could write: the caller, or whoever shared it (``shared_by``)."""
        owned = bool(summary.get("owned", True))
        if match.role != "user":
            return {"by_caller": False, "author_name": None}
        if match.author_user_id is None:
            return {"by_caller": owned, "author_name": None if owned else summary.get("shared_by")}
        by_caller = match.author_user_id == caller_id
        return {"by_caller": by_caller, "author_name": None if by_caller else match.author_name}


__all__ = [
    "DEFAULT_CONVERSATION_LIMIT",
    "DEFAULT_RESULT_LIMIT",
    "EXTENSION_ID",
    "ConversationSearch",
    "MessageMatch",
    "SearchHit",
    "first_match",
    "make_snippet",
    "normalize",
    "query_terms",
    "searchable_rows",
]
