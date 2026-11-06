"""The host's console-read surface over HTTP — :mod:`rb2.host.console_reads` behind a signature.

The read operations themselves are framework-free and live in ``rb2.host``. This is the thin
layer that mounts them: it turns query strings into the operations' own argument objects, runs the
blocking store reads off the event loop, and maps their refusals onto status codes. Nothing here
decides *what* an answer is — that is the host module's job, and a route that folded a payload of
its own would be a second read model to keep in step.

**Who may call.** Only the launcher, and only with a token minted for this instance and this
surface (:mod:`rb2.serve.launcher`, ADR 0026). Four scopes rather than one, because the console
tabs behind them are four different operator permissions and a token is a credential for exactly
one route family:

``host-analytics``
    the aggregated grains — facts, pulse, per-user usage — and the capability probe. Counts and
    money, no conversation content.
``host-conversations``
    the index, one transcript, and the bytes of a blob that transcript links. This is content.
``host-reports``
    what users filed and rated.
``host-inspect``
    the operator's history-table browser (inventory §8 open item 2, resolved here as a privileged
    host inspection route rather than a dropped one). Rows carry content, and it is the one
    surface that reads a table by name, so it is deliberately not a widening of the other three.

**End-user identity is ignored on purpose**, exactly as the analytics routes ignore it: these
reads span every tenant of the project (ADR 0022), and the operator authorization that gates them
is the launcher's, enforced before it mints a token at all.

**Only under the host authority.** :func:`console_reads_router` is mounted by
``rb2.serve.app`` when ``[storage] authority = host``; an instance-authority deployment keeps
answering the console from the launcher's aggregate copy, and nothing here is reachable.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Annotated, Any, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from rb2.core.identity import UserDirectory, user_directory
from rb2.host.console_reads import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    PAGE_DEFAULT,
    PAGE_MAX,
    REPORTS_PAGE_DEFAULT,
    REPORTS_PAGE_MAX,
    TABLE_PAGE_DEFAULT,
    TABLE_PAGE_MAX,
    InvalidCursor,
    ListQuery,
    RecordUndecodable,
    ReportQuery,
    Window,
    analytics_facts,
    analytics_pulse,
    analytics_users,
    browse_table,
    capabilities,
    list_conversations,
    list_reports,
    parse_cursor,
    read_conversation,
    read_conversation_blob,
)
from rb2.host.observability import console_family, console_rows, host_health, host_metrics
from rb2.serve.launcher import launcher_only

logger = logging.getLogger("serve.host_reads")

#: Where the surface lives. One prefix, so an image that serves it is recognisable by one probe
#: and a proxy rule can carry the whole of it.
PREFIX = "/api/host"

#: The scopes, named here beside the routes that accept them. The launcher's ``identity::Scope``
#: is the other half of each pair and the registry of all of them.
SCOPE_ANALYTICS = "host-analytics"
SCOPE_CONVERSATIONS = "host-conversations"
SCOPE_REPORTS = "host-reports"
SCOPE_INSPECT = "host-inspect"

T = TypeVar("T")


def _database(request: Request) -> Any:
    """The open record store, or a 503 — a server whose lifespan has not opened one yet has no
    answer to give, and saying "no conversations" would be a different, wrong answer."""
    db = getattr(request.app.state, "db", None)
    if db is None:
        raise HTTPException(status_code=503, detail="the record store is not open")
    return db


async def _name_owners(directory: UserDirectory, rows: list[dict]) -> None:
    """Put the directory's name and address beside each row's owner id, in place (ADR 0236).

    Asked of the identity contributor's own directory, never of a table read by name: an owner id
    is whatever that contributor issues — rb2-auth's `acct_…`, an application's own key — and
    only the directory that issued it can say who it names. One call for the distinct owners on
    the page, after the page is cut.

    A directory that cannot answer leaves every row with the id it carried: the page an operator
    asked for is still the answer, and a failed lookup must not become a failed transcript.
    """
    ids = sorted({row["user_id"] for row in rows if isinstance(row.get("user_id"), str) and row["user_id"]})
    if not ids:
        return
    try:
        found = await directory.get_users_by_ids(ids)
    except Exception:  # noqa: BLE001 - a naming failure degrades to ids, it never fails the read
        logger.warning("the user directory could not name %d conversation owner(s)", len(ids), exc_info=True)
        return
    for row in rows:
        user = found.get(row.get("user_id") or "")
        if user is not None:
            row["user_name"] = user.name
            row["user_email"] = user.email


async def _read(operation: Callable[[], T], *, what: str) -> T:
    """Run one blocking store read off the event loop, mapping its refusals to status codes.

    Blocking work goes to a worker thread for the reason the analytics scan does: these are
    CPU-bound decodes over every row the project has, and running one on the event loop would
    stall every other request on this process for its whole duration.
    """
    # T20: one observation per console read — how long the scan took and how many rows it
    # answered with, on the bounded family label the route's own description names. No tenant,
    # project or conversation reaches the series.
    started = time.perf_counter()
    family = console_family(what)
    try:
        answer = await asyncio.to_thread(operation)
        host_metrics().read_served(family, seconds=time.perf_counter() - started, rows=console_rows(answer))
        return answer
    except InvalidCursor as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RecordUndecodable as exc:
        # The host cannot read its own store — a wrong key, a transplanted row. Never an empty
        # page: the console would report a project with no conversations.
        host_metrics().read_failed(family)
        host_health().store_failed("store_undecodable")
        logger.error("host console read %s could not decode a record: %s", what, exc)
        raise HTTPException(status_code=503, detail="the record store could not be decoded") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 — surfaced as 503 below, with the cause logged
        host_metrics().read_failed(family)
        host_health().store_failed()
        logger.exception("host console read %s failed", what)
        raise HTTPException(status_code=503, detail=f"{what} failed") from exc


async def _scanned(request: Request, operation: Callable[[Callable[[], bool]], T], *, what: str) -> T:
    """A read that scans the whole project, cancelled when the caller hangs up.

    A console tab the operator navigated away from must not keep a worker thread reading every row
    in the store to its end (the constitution's deterministic-teardown rule, which is also why the
    scan carries its own deadline).
    """
    cancelled = threading.Event()

    async def watch_disconnect() -> None:
        while not cancelled.is_set():
            if await request.is_disconnected():
                cancelled.set()
                return
            await asyncio.sleep(0.1)

    watcher = asyncio.create_task(watch_disconnect())
    try:
        return await _read(lambda: operation(cancelled.is_set), what=what)
    except asyncio.CancelledError:
        cancelled.set()
        raise
    finally:
        cancelled.set()
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher


def _window(from_day: str, to_day: str, from_hour: str, to_hour: str, tz_offset_minutes: int) -> Window:
    return Window(
        from_day=from_day,
        to_day=to_day,
        from_hour=from_hour,
        to_hour=to_hour,
        tz_offset_minutes=tz_offset_minutes,
    )


def console_reads_router(*, withhold_conversations: bool = False) -> APIRouter:
    """Every host console-read route, each behind the one scope it accepts.

    ``withhold_conversations`` (``RagbitsApp.withhold_conversations()``, ADR 0231) leaves out every
    route that serves content — the conversations family and the table browser — so they 404
    whatever token arrives. Analytics, reports and the capability probe stay."""
    router = APIRouter(prefix=PREFIX)

    # --- the probe ------------------------------------------------------------------------

    @router.get("/capabilities", dependencies=[Depends(launcher_only(SCOPE_ANALYTICS))])
    async def host_capabilities(
        request: Request,
        agent: Annotated[list[str] | None, Query()] = None,
    ) -> dict:
        """What this host answers and in what shape — the launcher's "does this image serve the
        console reads" question, and the one that used to be ``analytics::knows_project``."""
        db = _database(request)
        return await _read(lambda: capabilities(db, agents=agent), what="the capability probe")

    # --- analytics ------------------------------------------------------------------------

    @router.get("/analytics/facts", dependencies=[Depends(launcher_only(SCOPE_ANALYTICS))])
    async def host_analytics_facts(
        request: Request,
        limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
        tenant_id: str | None = None,
        agent: Annotated[list[str] | None, Query()] = None,
    ) -> dict:
        """Every analytics grain for the project, from the host's own store."""
        db = _database(request)
        return await _scanned(
            request,
            lambda cancelled: analytics_facts(db, agents=agent, limit=limit, tenant_id=tenant_id, cancelled=cancelled),
            what="the analytics facts scan",
        )

    @router.get("/analytics/pulse", dependencies=[Depends(launcher_only(SCOPE_ANALYTICS))])
    async def host_analytics_pulse(
        request: Request,
        tenant_id: str | None = None,
        agent: Annotated[list[str] | None, Query()] = None,
    ) -> dict:
        """The console card's rollup: project totals, the last hour's usage series, latest activity."""
        db = _database(request)
        now = datetime.now(timezone.utc)
        return await _scanned(
            request,
            lambda cancelled: analytics_pulse(db, agents=agent, now=now, tenant_id=tenant_id, cancelled=cancelled),
            what="the analytics pulse scan",
        )

    @router.get("/analytics/users", dependencies=[Depends(launcher_only(SCOPE_ANALYTICS))])
    async def host_analytics_users(
        request: Request,
        tenant_id: str | None = None,
        agent: Annotated[list[str] | None, Query()] = None,
    ) -> dict:
        """Per-user usage for the Access tab — spend by the turn's actor, ownership counted apart."""
        db = _database(request)
        now = datetime.now(timezone.utc)
        return await _scanned(
            request,
            lambda cancelled: analytics_users(db, agents=agent, now=now, tenant_id=tenant_id, cancelled=cancelled),
            what="the per-user usage scan",
        )

    if not withhold_conversations:
        _mount_content_reads(router)

    # --- reports ----------------------------------------------------------------------------

    @router.get("/reports", dependencies=[Depends(launcher_only(SCOPE_REPORTS))])
    async def host_list_reports(
        request: Request,
        kinds: str | None = None,
        from_day: str = "",
        to_day: str = "",
        from_hour: str = "",
        to_hour: str = "",
        tz: int = 0,
        offset: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=REPORTS_PAGE_MAX)] = REPORTS_PAGE_DEFAULT,
        tenant_id: str | None = None,
    ) -> dict:
        """This project's reports and ratings as one listing.

        ``kinds`` absent is no kind filter; ``kinds=`` (present and empty) is a filter that
        matches nothing, which is what "no kind selected" says — the distinction the launcher's
        own ``ReportQuery`` already draws.
        """
        db = _database(request)
        selected = None if kinds is None else [kind for kind in kinds.split(",") if kind]
        query = ReportQuery(
            kinds=selected,
            window=_window(from_day, to_day, from_hour, to_hour, tz),
            tenant_id=tenant_id,
            offset=offset,
            limit=limit,
        )
        return await _read(lambda: list_reports(db, query), what="the reports listing")

    return router


def _mount_content_reads(router: APIRouter) -> None:
    """The routes that serve conversation content: the operator's table browser and the
    conversations family. Mounted unless the application withholds conversations (ADR 0231)."""

    # --- the operator's table browser -------------------------------------------------------

    @router.get("/inspect/tables/{table}", dependencies=[Depends(launcher_only(SCOPE_INSPECT))])
    async def host_browse_table(
        request: Request,
        table: str,
        after: str | None = None,
        limit: Annotated[int, Query(ge=1, le=TABLE_PAGE_MAX)] = TABLE_PAGE_DEFAULT,
        tenant_id: str | None = None,
    ) -> dict:
        """One page of a history table in key order. A table the browser does not know 404s —
        the console names a history table, never an arbitrary namespace."""
        db = _database(request)
        cursor = await _read(lambda: parse_cursor(after), what="the cursor")
        page = await _read(
            lambda: browse_table(db, table, after=cursor, limit=limit, tenant_id=tenant_id),
            what="the history table read",
        )
        if page is None:
            raise HTTPException(status_code=404, detail="unknown history table")
        return page

    # --- conversations ----------------------------------------------------------------------

    @router.get("/conversations", dependencies=[Depends(launcher_only(SCOPE_CONVERSATIONS))])
    async def host_list_conversations(
        request: Request,
        search: str = "",
        from_day: str = "",
        to_day: str = "",
        from_hour: str = "",
        to_hour: str = "",
        tz: int = 0,
        offset: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=PAGE_MAX)] = PAGE_DEFAULT,
        tenant_id: str | None = None,
        owners: bool = False,
    ) -> dict:
        """The conversation index: filtered over the whole record, then cut to one page.

        ``owners=1`` asks for the directory's name beside each owner id. The *launcher* decides
        whether to ask (ADR 0145): this token proves the call came from it, not which operator is
        behind it, so the question "may this person be told who these people are" is answered where
        that person's permissions are known. Left off, a row carries the id it always carried."""
        db = _database(request)
        # A contributed directory names owners (ADR 0236); without one the host's own fallback
        # reads `auth/users` by name, as before.
        directory = user_directory(request.app) if owners else None
        query = ListQuery(
            search=search,
            window=_window(from_day, to_day, from_hour, to_hour, tz),
            tenant_id=tenant_id,
            offset=offset,
            limit=limit,
            owners=owners and directory is None,
        )
        payload = await _read(lambda: list_conversations(db, query), what="the conversation index")
        if directory is not None:
            await _name_owners(directory, payload["conversations"])
        return payload

    @router.get(
        "/conversations/{tenant_id}/{conversation_id}",
        dependencies=[Depends(launcher_only(SCOPE_CONVERSATIONS))],
    )
    async def host_read_conversation(
        request: Request, tenant_id: str, conversation_id: str, owners: bool = False
    ) -> dict:
        """One transcript. An id the record has never seen 404s; an erased one answers with its
        gravestone, because "erased" and "never existed" are different answers.

        ``owners`` on the same terms as the index above: a field one screen carries and the other
        withholds is the same leak wearing one more click."""
        db = _database(request)
        directory = user_directory(request.app) if owners else None
        payload = await _read(
            lambda: read_conversation(db, tenant_id, conversation_id, owners=owners and directory is None),
            what="the transcript read",
        )
        if payload is None:
            raise HTTPException(status_code=404, detail="unknown conversation")
        if directory is not None:
            await _name_owners(directory, [payload])
        return payload

    @router.get(
        "/conversations/{tenant_id}/{conversation_id}/blobs/{digest}",
        dependencies=[Depends(launcher_only(SCOPE_CONVERSATIONS))],
    )
    async def host_read_blob(request: Request, tenant_id: str, conversation_id: str, digest: str) -> Response:
        """The bytes of a blob this conversation links. Served as a forced download for the same
        reason the agent's own blob route is: the media type is client-supplied, so an uploaded
        ``text/html`` or SVG must never render inline on this origin."""
        db = _database(request)
        found = await _read(
            lambda: read_conversation_blob(db, tenant_id, conversation_id, digest),
            what="the blob read",
        )
        if found is None:
            raise HTTPException(status_code=404, detail="unknown blob")
        data, media_type = found
        return Response(
            content=data,
            media_type=media_type,
            headers={"Content-Disposition": "attachment", "X-Content-Type-Options": "nosniff"},
        )
