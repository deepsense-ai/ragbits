"""The two fixed dataset operations: discover what an application declared, and read one dataset.

Both answer only a call the launcher signed for this instance with the analytics scope — the same
gate as the native facts (:mod:`.access`). Discovery is therefore authenticated: the column schemas
and default panels an application declares are console data, and never appear in the public
``/api/config``.

``GET  /api/analytics/datasets`` — ``{"schema_version": 1, "datasets": [descriptor…], "insights":
{readiness}, "layout"?: {title, panels, rest}}``. Served whenever the feature is on, even with no
dataset, because it also carries the module's Insights readiness (:mod:`.readiness`); ``layout`` is
the application's shipped Insights layout, when it configured one.

``POST /api/analytics/datasets/{id}/query`` — body ``{"limit"?: int, "filters"?: [{column, op,
value}]}``; answers ``{"dataset", "rows", "metrics", "stats"}``.

``GET  /api/analytics/datasets/imports`` — only when the application configured a layout import:
``{"panels": [{dataset, title, config}…]}``, the operator's panels an earlier dashboard saved,
mapped by the application onto its datasets. Discovery says ``"imports": true`` when it exists.

The failure answers are distinct on purpose, because the console must not render any of them as an
empty table: ``404`` unknown dataset, ``422`` a query the declaration does not allow, ``403`` the
application's own access rule refused the operator, ``502`` with ``error: provider_failed`` or
``provider_contract`` when the provider raised or answered outside its declaration, ``504`` with
``error: provider_timeout`` when it outlived its deadline.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import threading
import time
from collections.abc import Sequence
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from rb2.ext.http import database, runtime

from .access import require_launcher_read
from .datasets import (
    MAX_FILTERS,
    Dataset,
    DatasetAccessDenied,
    DatasetContext,
    DatasetQueryError,
    LayoutImport,
    ProviderContractError,
    discovery_payload,
    normalize_imports,
    normalize_result,
)
from .readiness import InsightsLayout, readiness

logger = logging.getLogger("serve")

#: How long past its deadline a provider may run before the call gives up on it. A synchronous
#: provider cannot be interrupted, only told (``context.cancelled()``); this bounds the wait.
GRACE_SECONDS = 2.0
#: A layout import reads one operator's saved layout; kept inside the launcher's relay budget.
IMPORT_TIMEOUT_SECONDS = 20.0


class QueryBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    limit: StrictInt | None = None
    filters: list[dict[str, Any]] = Field(default_factory=list, max_length=MAX_FILTERS)


def _error(status: int, error: str, detail: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": error, "detail": detail})


def _database_or_none(request: Request) -> Any:
    """The server's database, or ``None`` while it is not open — a provider over its own data needs
    none, so a dataset read never fails for want of it."""
    try:
        return database(request)
    except HTTPException:
        return None


async def run_dataset(
    dataset: Dataset,
    body: QueryBody,
    *,
    db: Any,
    operator: str | None,
    disconnected: Any = None,
    state_of: Any = None,
) -> JSONResponse | dict[str, Any]:
    """Validate, execute and check one read. ``disconnected`` is an async predicate, when known;
    ``state_of`` answers an extension's running state by id (:meth:`DatasetContext.state_of`)."""
    try:
        query = dataset.query(body.limit, body.filters)
    except DatasetQueryError as exc:
        return _error(422, "invalid_query", str(exc))

    cancelled = threading.Event()
    context = DatasetContext(
        dataset=dataset.id,
        db=db,
        operator=operator,
        deadline=time.monotonic() + dataset.deadline_seconds,
        _cancelled=cancelled.is_set,
        **({"_state_of": state_of} if state_of is not None else {}),
    )

    async def watch_disconnect() -> None:
        while disconnected is not None and not cancelled.is_set():
            if await disconnected():
                cancelled.set()
                return
            await asyncio.sleep(0.1)

    watcher = asyncio.create_task(watch_disconnect())
    try:
        if dataset.is_async:
            call = dataset.provider(query, context)
        else:
            call = asyncio.to_thread(dataset.provider, query, context)
        result = await asyncio.wait_for(call, timeout=dataset.deadline_seconds + GRACE_SECONDS)
        return normalize_result(dataset, query, result)
    except asyncio.TimeoutError:
        logger.warning("analytics dataset %s provider exceeded its deadline", dataset.id)
        return _error(504, "provider_timeout", "the dataset provider did not answer in time")
    except asyncio.CancelledError:
        raise
    except DatasetAccessDenied as exc:
        return _error(403, "access_denied", str(exc) or "the application refused this dataset read")
    except ProviderContractError as exc:
        logger.error("analytics dataset %s provider broke its contract: %s", dataset.id, exc)
        return _error(502, "provider_contract", f"the dataset provider answered outside its declaration: {exc}")
    except Exception:  # noqa: BLE001 — a provider failure is an answer, with its cause logged
        logger.exception("analytics dataset %s provider failed", dataset.id)
        return _error(502, "provider_failed", "the dataset provider failed")
    finally:
        cancelled.set()
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher


async def run_import(datasets: Sequence[Dataset], layout_import: LayoutImport, operator: str | None) -> Any:
    """Call the application's layout import and check its answer. A failure is an answer too."""
    try:
        call = getattr(layout_import, "__call__", None)  # noqa: B004 — a callable object's own method
        if inspect.iscoroutinefunction(layout_import) or inspect.iscoroutinefunction(call):
            pending = layout_import(operator)
        else:
            pending = asyncio.to_thread(layout_import, operator)
        panels = await asyncio.wait_for(pending, timeout=IMPORT_TIMEOUT_SECONDS)
        return normalize_imports(datasets, panels)
    except asyncio.TimeoutError:
        logger.warning("analytics layout import exceeded its deadline")
        return _error(504, "import_timeout", "the layout import did not answer in time")
    except asyncio.CancelledError:
        raise
    except DatasetAccessDenied as exc:
        return _error(403, "access_denied", str(exc) or "the application refused this layout import")
    except ProviderContractError as exc:
        logger.error("analytics layout import broke its contract: %s", exc)
        return _error(502, "import_contract", f"the layout import answered outside its contract: {exc}")
    except Exception:  # noqa: BLE001 — an import failure is an answer, with its cause logged
        logger.exception("analytics layout import failed")
        return _error(502, "import_failed", "the layout import failed")


def _discovery(
    datasets: Sequence[Dataset], *, native: bool, layout: InsightsLayout | None, imports: bool
) -> dict[str, Any]:
    payload = discovery_payload(datasets, imports=imports)
    payload["insights"] = readiness(datasets, native=native, layout=layout)
    if layout is not None:
        payload["layout"] = layout.descriptor()
    return payload


async def _enabled_owners(request: Request, owners: dict[str, str]) -> set[str] | None:
    """The provider ids whose extension is enabled on this server right now, or ``None`` when every
    dataset is the application's own and there is nothing to check (ADR 0270)."""
    if not owners:
        return None
    try:
        rt = runtime(request)
    except HTTPException:
        return set()
    off = await rt.switched_off()
    return {owner for owner in set(owners.values()) if owner in rt.extensions and owner not in off}


def dataset_router(
    datasets: Sequence[Dataset],
    layout_import: LayoutImport | None = None,
    *,
    owners: dict[str, str] | None = None,
    native: bool = True,
    layout: InsightsLayout | None = None,
) -> APIRouter:
    """The dataset operations. Discovery is always served — it carries the Insights readiness, which
    an application without datasets still has — but with no datasets configured there is no read or
    import operation to call, rather than one that answers nothing.

    ``owners`` maps a provided dataset's id to the extension that provides it
    (:mod:`.providers`); such a dataset is discovered and read only while that extension is enabled.
    ``native`` says whether the conversation read model is served, for the readiness summary.
    """
    router = APIRouter()
    if not datasets:

        @router.get("/api/analytics/datasets", dependencies=[Depends(require_launcher_read)])
        async def api_analytics_no_datasets() -> dict[str, Any]:
            return _discovery([], native=native, layout=layout, imports=False)

        return router
    owners = dict(owners or {})
    by_id = {dataset.id: dataset for dataset in datasets}

    async def visible(request: Request) -> list[Dataset]:
        enabled = await _enabled_owners(request, owners)
        if enabled is None:
            return list(datasets)
        return [d for d in datasets if d.id not in owners or owners[d.id] in enabled]

    if layout_import is not None:
        # Registered before the `{dataset_id}` routes so the fixed path is never read as an id.
        @router.get("/api/analytics/datasets/imports", dependencies=[Depends(require_launcher_read)])
        async def api_analytics_dataset_imports(
            request: Request, operator: str | None = Query(None, max_length=512)
        ) -> Any:
            return await run_import(await visible(request), layout_import, operator)

    @router.get("/api/analytics/datasets", dependencies=[Depends(require_launcher_read)])
    async def api_analytics_datasets(request: Request) -> dict[str, Any]:
        return _discovery(await visible(request), native=native, layout=layout, imports=layout_import is not None)

    @router.post("/api/analytics/datasets/{dataset_id}/query", dependencies=[Depends(require_launcher_read)])
    async def api_analytics_dataset_query(
        request: Request,
        dataset_id: str,
        body: QueryBody,
        operator: str | None = Query(None, max_length=512),
    ) -> Any:
        dataset = by_id.get(dataset_id)
        if dataset is None or dataset not in await visible(request):
            return _error(404, "unknown_dataset", "unknown dataset")
        return await run_dataset(
            dataset,
            body,
            db=_database_or_none(request),
            operator=operator,
            disconnected=request.is_disconnected,
            state_of=lambda extension_id: (getattr(request.app.state, "extension_states", None) or {}).get(
                extension_id
            ),
        )

    return router
