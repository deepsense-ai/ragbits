"""Search over a user's conversation history — a serve extension.

One route, ``GET /api/search?q=…``, and one panel: a literal, case-insensitive match over the
visible prose of the caller's most recent conversations — the ones they own and the ones
shared with them, the same set the sidebar lists. No index, no schema, nothing persisted: a
search is one read snapshot over the core event log. Installed means on::

    from rb2.search import search

    app.use(search(conversation_limit=100, result_limit=30))   # the defaults; use() is optional

The limits bound one request's work. They are announced under ``features.search`` so the panel
can say how far back a search reaches.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from rb2.core.extension import Extension
from rb2.history.config import load_env
from rb2.web.surface import WebSurface

from .search import (
    DEFAULT_CONVERSATION_LIMIT,
    DEFAULT_RESULT_LIMIT,
    EXTENSION_ID,
    ConversationSearch,
    SearchHit,
    first_match,
    make_snippet,
    normalize,
)

CONVERSATION_LIMIT_ENV = "RAGBITS_SEARCH_CONVERSATION_LIMIT"
RESULT_LIMIT_ENV = "RAGBITS_SEARCH_RESULT_LIMIT"


@dataclass
class SearchExtension(Extension):
    conversation_limit: int = DEFAULT_CONVERSATION_LIMIT
    result_limit: int = DEFAULT_RESULT_LIMIT


def search(*, conversation_limit: int | None = None, result_limit: int | None = None) -> SearchExtension:
    """The app's declaration, for limits other than the defaults or the environment's."""
    from .router import router

    conversation_limit = _limit(conversation_limit, CONVERSATION_LIMIT_ENV, DEFAULT_CONVERSATION_LIMIT)
    result_limit = _limit(result_limit, RESULT_LIMIT_ENV, DEFAULT_RESULT_LIMIT)
    ext = SearchExtension(
        id=EXTENSION_ID,
        routers=[router],
        surfaces={"web": WebSurface(ui_dir=Path(__file__).parent / "ui")},
        conversation_limit=conversation_limit,
        result_limit=result_limit,
    )
    ext.config = lambda: {
        "enabled": True,
        "conversation_limit": ext.conversation_limit,
        "result_limit": ext.result_limit,
    }
    return ext


def _limit(explicit: int | None, env: str, default: int) -> int:
    if explicit is None:
        load_env()
        raw = os.getenv(env)
        if raw is None:
            return default
        try:
            explicit = int(raw)
        except ValueError as exc:
            raise ValueError(f"{env}={raw!r} is not an integer") from exc
    if explicit < 1:
        raise ValueError(f"a search limit must be at least 1, got {explicit}")
    return explicit


def extension() -> SearchExtension:
    """The zero-config entry point: the defaults, or the environment's limits."""
    return search()


__all__ = [
    "CONVERSATION_LIMIT_ENV",
    "DEFAULT_CONVERSATION_LIMIT",
    "DEFAULT_RESULT_LIMIT",
    "EXTENSION_ID",
    "RESULT_LIMIT_ENV",
    "ConversationSearch",
    "SearchExtension",
    "SearchHit",
    "extension",
    "first_match",
    "make_snippet",
    "normalize",
    "search",
]
