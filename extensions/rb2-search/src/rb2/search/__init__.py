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
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from rb2.ext import WEB_CHANNEL_ID, Extension, Server, ServerContext, WebSurface
from rb2.ext.config import load_env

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


@dataclass(frozen=True)
class SearchLimits:
    """How far one search reaches — the search extension's state (ADR 0256)."""

    conversation_limit: int = DEFAULT_CONVERSATION_LIMIT
    result_limit: int = DEFAULT_RESULT_LIMIT


def search(*, conversation_limit: int | None = None, result_limit: int | None = None) -> Extension:
    """The app's configuration, for limits other than the defaults or the environment's."""
    from .router import router

    limits = SearchLimits(
        conversation_limit=_limit(conversation_limit, CONVERSATION_LIMIT_ENV, DEFAULT_CONVERSATION_LIMIT),
        result_limit=_limit(result_limit, RESULT_LIMIT_ENV, DEFAULT_RESULT_LIMIT),
    )

    @asynccontextmanager
    async def lifespan(ctx: ServerContext) -> AsyncIterator[SearchLimits]:
        yield limits

    return Extension(
        EXTENSION_ID,
        server=Server(
            routers=[router],
            lifespan=lifespan,
            config=lambda: {
                "enabled": True,
                "conversation_limit": limits.conversation_limit,
                "result_limit": limits.result_limit,
            },
        ),
        surfaces={WEB_CHANNEL_ID: WebSurface(ui_dir=Path(__file__).parent / "ui")},
    )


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


def extension() -> Extension:
    """The zero-config entry point: the defaults, or the environment's limits."""
    return search()


__all__ = [
    "CONVERSATION_LIMIT_ENV",
    "DEFAULT_CONVERSATION_LIMIT",
    "DEFAULT_RESULT_LIMIT",
    "EXTENSION_ID",
    "RESULT_LIMIT_ENV",
    "ConversationSearch",
    "SearchLimits",
    "SearchHit",
    "extension",
    "first_match",
    "make_snippet",
    "normalize",
    "search",
]
