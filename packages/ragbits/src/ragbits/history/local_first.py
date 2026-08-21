"""Local-first reads, supplemented from the aggregate (@nb/adr/0032).

A read serves from the instance's own database and whatever it does not hold is fetched from the
launcher-hosted aggregate (@nb/adr/0036) and **merged by id, local winning**. Local-first is what
keeps read-your-own-writes without a watermark protocol: an instance is always current for its
own writes, and the aggregate is only ever asked for rows this instance never had — a
conversation that lived on another instance before a cohort move, the turns that came before a
lease handover, rows evicted after acknowledgement.

The module is the one place the read path meets the aggregate:

- :class:`AggregateReader` is the instance's side of ``GET /ragbits/aggregate/rows`` and
  ``GET /ragbits/aggregate/blobs`` — the generic range read of @nb/adr/0036, paged to the end, keys
  and values decoded back into what a ``ReadView`` would have returned. A row's ``turn_id`` is
  ignored on purpose: since @nb/adr/0038 it may name a ``change`` envelope rather than a turn,
  and nothing about a read depends on which writer put the row there.
- :func:`merge` is the rule: remote rows first, local rows over them, the union sorted in key
  order — the same order a prefix scan yields, so callers fold the merged list exactly as they
  fold a local one.
- :func:`install` / :func:`reader_for` hand a reader to the stores without threading it through
  every ``AguiStore(db)`` call site, the way ``Database.outbox_writer`` is set once at boot for
  the write side. Without an aggregate nothing is installed and every read is what it was.

The aggregate is supplementary, never authoritative for a request: when it is unreachable the
read answers from local rows alone and logs a rate-limited warning, rather than failing a page
load that local data can still serve. What that costs is honest — an evicted or handed-over
conversation reads short until the aggregate returns — and it is the price @nb/adr/0032 names
for putting the aggregate on the read path.

Only the async read surface supplements (``aget_conversation``, ``aload_events``,
``alist_conversations``, ``amaterialize``, ``RedbBlobStore.aget``): the sync methods run inside
a turn's write transaction or a worker thread, where a network round-trip is exactly what
@nb/adr/0025 forbids holding a view across. ``next_turn_index`` stays local as well — numbering
after a handover is the lease's business (@nb/adr/0032, deepsense-ai/ragbits#155), which
reads ``last_replicated_seq`` from the lease row, not from a row scan.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any, TypeVar

import httpx
from rb2.db import Database, TableRef

from .drain import ROUTE_PREFIX, AggregateUnavailable, wire_key

logger = logging.getLogger(__name__)

#: The launcher caps one page at 1000 rows; ask for the cap and follow ``next`` to the end.
PAGE_SIZE = 1000
#: A warning about an unreachable aggregate repeats at most this often per reader.
WARN_EVERY_S = 60.0

Row = tuple[tuple, dict]
T = TypeVar("T")


# --------------------------------------------------------------------------------------
# Wire decoding — the inverse of ``drain.wire_key`` / ``drain.wire_json_default``
# --------------------------------------------------------------------------------------


def decode_key(table: TableRef, key: list) -> tuple:
    """A wire key back into the tuple ``rb2.db`` keys by: bytes columns arrive as unpadded
    base64url (``sqlite.rs`` ``from_sql``), everything else as itself."""
    spec = table.spec
    if spec is None:
        return tuple(key)
    out = []
    for column, part in zip(spec.key, key, strict=False):
        if column.kind == "bytes" and isinstance(part, str):
            out.append(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        else:
            out.append(part)
    return tuple(out)


def decode_value(value: Any, *, field: str | None = None) -> Any:
    """A JSON row value back into what the local row carried: ``{"$bytes": b64}`` → ``bytes``,
    and an ISO-8601 string under a ``*_at`` field → aware ``datetime`` (``tables.py``: timestamps
    are datetimes in every row; the wire has no other way to tell them from text)."""
    if isinstance(value, dict):
        if set(value) == {"$bytes"} and isinstance(value["$bytes"], str):
            return base64.b64decode(value["$bytes"])
        return {k: decode_value(v, field=k) for k, v in value.items()}
    if isinstance(value, list):
        return [decode_value(v) for v in value]
    if isinstance(value, str) and field is not None and field.endswith("_at"):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return value
    return value


def decode_row(table: TableRef, row: dict) -> Row:
    return decode_key(table, row["key"]), decode_value(row["value"])


# --------------------------------------------------------------------------------------
# The merge rule
# --------------------------------------------------------------------------------------


def merge(local: Iterable[Row], remote: Iterable[Row]) -> list[Row]:
    """Union by key, **local wins**, in key order — what a prefix scan over both would yield."""
    merged: dict[tuple, dict] = {key: value for key, value in remote}
    merged.update(dict(local))
    return sorted(merged.items(), key=lambda item: item[0])


# --------------------------------------------------------------------------------------
# The reader — the aggregate API is the contract, never the engine (@nb/adr/0036)
# --------------------------------------------------------------------------------------


class AggregateReader:
    """Range reads and blob fetches against ``/ragbits/aggregate/*`` under the project token."""

    def __init__(self, url: str, token: str, *, timeout_s: float = 10.0) -> None:
        self.url = url.rstrip("/")
        self._http = httpx.AsyncClient(
            base_url=self.url + ROUTE_PREFIX,
            headers={"Authorization": f"Bearer {token}"},
            timeout=httpx.Timeout(timeout_s, connect=5.0),
        )
        self._last_warning = 0.0

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _send(self, request: Callable[[], Any]) -> httpx.Response:
        try:
            response = await request()
        except httpx.HTTPError as exc:
            raise AggregateUnavailable(f"{self.url}: {exc}") from exc
        if response.status_code >= 500:
            raise AggregateUnavailable(f"{self.url}: {response.status_code} {response.text[:200]}")
        return response

    async def read_range(self, table: TableRef, *prefix: object) -> list[Row]:
        """Every row of ``table`` whose key starts with ``prefix``, in key order, decoded — the
        aggregate's pages followed to the last. A ``400`` (a table the aggregate was never told
        about, e.g. before the first schema registration) reads as no rows."""
        rows: list[Row] = []
        after: list | None = None
        while True:
            params: dict[str, Any] = {
                "module": table.module_id,
                "table": table.name,
                "key_prefix": json.dumps(wire_key(prefix)),
                "limit": PAGE_SIZE,
            }
            if after is not None:
                params["after"] = json.dumps(after)
            response = await self._send(lambda: self._http.get("/rows", params=params))
            if response.status_code == 400:
                logger.debug("aggregate refused a read of %s: %s", table.full, response.text[:200])
                return rows
            if response.status_code != 200:
                raise AggregateUnavailable(f"{self.url}: GET /rows → {response.status_code} {response.text[:200]}")
            page = response.json()
            rows.extend(decode_row(table, row) for row in page.get("rows") or [])
            after = page.get("next")
            if not after:
                return rows

    async def get(self, table: TableRef, key: tuple) -> dict | None:
        """One row by full key, or ``None``."""
        rows = await self.read_range(table, *key)
        return rows[0][1] if rows else None

    async def get_blob(self, tenant: str, digest: str) -> tuple[bytes, str] | None:
        """``GET /blobs/{tenant}/{digest}`` → ``(bytes, media_type)``, or ``None`` when the
        aggregate holds no such blob for the tenant."""
        response = await self._send(lambda: self._http.get(f"/blobs/{tenant}/{digest}"))
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise AggregateUnavailable(f"{self.url}: GET /blobs → {response.status_code} {response.text[:200]}")
        return response.content, response.headers.get("content-type") or "application/octet-stream"

    async def tolerant(self, coro: Any, fallback: T) -> T:
        """Await a read, answering ``fallback`` when the aggregate is unreachable: the page is
        served from local rows and the operator sees a warning at most every :data:`WARN_EVERY_S`."""
        try:
            return await coro
        except AggregateUnavailable as exc:
            now = time.monotonic()
            if now - self._last_warning >= WARN_EVERY_S:
                self._last_warning = now
                logger.warning("aggregate unreachable; reads are local-only until it returns: %s", exc)
            return fallback


# --------------------------------------------------------------------------------------
# Installation — one reader per database, set at boot beside the drain
# --------------------------------------------------------------------------------------

_READERS: dict[int, AggregateReader] = {}


def install(db: Database, reader: AggregateReader) -> Callable[[], None]:
    """Make ``reader`` the supplement for reads on ``db``; returns the uninstall."""
    _READERS[id(db)] = reader

    def uninstall() -> None:
        if _READERS.get(id(db)) is reader:
            del _READERS[id(db)]

    return uninstall


def reader_for(db: Database) -> AggregateReader | None:
    """The reader installed for ``db``, or ``None`` when this instance has no aggregate."""
    return _READERS.get(id(db))


# --------------------------------------------------------------------------------------
# The two read shapes every store needs
# --------------------------------------------------------------------------------------


async def supplemented_prefix(db: Database, table: TableRef, *prefix: object) -> list[Row]:
    """``view.prefix(table, *prefix)`` merged with the aggregate's rows under the same prefix.
    Local and remote are read concurrently; with no reader installed it is the local scan."""
    local = db.aread(lambda view: view.prefix(table, *prefix))
    reader = reader_for(db)
    if reader is None:
        return await local
    local_rows, remote_rows = await asyncio.gather(local, reader.tolerant(reader.read_range(table, *prefix), []))
    return merge(local_rows, remote_rows)


async def supplemented_get(db: Database, table: TableRef, key: tuple) -> dict | None:
    """``view.get(table, key)``, asking the aggregate only on a local miss — local wins, so a
    local hit never needs the round-trip."""
    row = await db.aread(lambda view: view.get(table, key))
    if row is not None:
        return row
    reader = reader_for(db)
    if reader is None:
        return None
    return await reader.tolerant(reader.get(table, key), None)
