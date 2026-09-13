"""Cursor browsing of primary history tables, separately from capped analytical fact scans."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from rb2.history import tables
from rb2.db import pack_key

from .access import require_launcher_read

TABLES = {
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
TABLES["tool_calls"] = tables.AGUI_EVENTS


def browser_router() -> APIRouter:
    router = APIRouter(dependencies=[Depends(require_launcher_read)])

    @router.get("/api/analytics/tables/{table}")
    async def browse(
        request: Request,
        table: str,
        after: str | None = Query(None, max_length=4096),
        limit: int = Query(100, ge=1, le=200),
    ) -> dict:
        if table not in TABLES:
            raise HTTPException(404, "Unknown history table")
        try:
            cursor = json.loads(after) if after is not None else None
            if cursor is not None and (
                not isinstance(cursor, list)
                or not 1 <= len(cursor) <= 8
                or any(type(value) not in (str, int) for value in cursor)
            ):
                raise ValueError("Invalid cursor")
            lower = pack_key(*cursor) + b"\x00" if cursor is not None else None
        except (ValueError, TypeError) as exc:
            raise HTTPException(422, "Invalid cursor") from exc

        def read() -> dict:
            with request.app.state.db.read() as view:
                rows = view.range(TABLES[table], lo=lower, limit=limit + 1)
            more = len(rows) > limit
            page = rows[:limit]
            next_key = page[-1][0] if more else None
            if table == "tool_calls":
                page = [(key, value) for key, value in page if value.get("event_type") == "TOOL_CALL_START"]
            return jsonable_encoder(
                {
                    "source": "instance",
                    "table": table,
                    "rows": [{"key": key, "value": value} for key, value in page],
                    "next": next_key,
                },
                custom_encoder={
                    bytes: lambda value: {"binary_bytes": len(value)},
                    datetime: lambda value: value.isoformat(),
                },
            )

        return await asyncio.to_thread(read)

    return router
