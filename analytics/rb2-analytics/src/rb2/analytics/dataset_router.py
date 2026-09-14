"""The two fixed dataset operations: discover what an application declared, and read one dataset.

Both answer only a call the launcher signed for this instance with the analytics scope — the same
gate as the native facts (:mod:`.access`). Discovery is therefore authenticated: the column schemas
and default panels an application declares are console data, and never appear in the public
``/api/config``.

``GET  /api/analytics/datasets`` — ``{"schema_version": 1, "datasets": [descriptor…]}``.

``POST /api/analytics/datasets/{id}/query`` — body ``{"limit"?: int, "filters"?: [{column, op,
value}]}``; answers ``{"dataset", "rows", "metrics", "stats"}``.

The failure answers are distinct on purpose, because the console must not render any of them as an
empty table: ``404`` unknown dataset, ``422`` a query the declaration does not allow, ``403`` the
application's own access rule refused the operator, ``502`` with ``error: provider_failed`` or
``provider_contract`` when the provider raised or answered outside its declaration, ``504`` with
``error: provider_timeout`` when it outlived its deadline.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from collections.abc import Sequence
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from .access import require_launcher_read
from .datasets import (
    MAX_FILTERS,
    Dataset,
    DatasetAccessDenied,
    DatasetContext,
    DatasetQueryError,
    ProviderContractError,
    discovery_payload,
    normalize_result,
)

logger = logging.getLogger("serve")

#: How long past its deadline a provider may run before the call gives up on it. A synchronous
#: provider cannot be interrupted, only told (``context.cancelled()``); this bounds the wait.
GRACE_SECONDS = 2.0


class QueryBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    limit: StrictInt | None = None
    filters: list[dict[str, Any]] = Field(default_factory=list, max_length=MAX_FILTERS)


def _error(status: int, error: str, detail: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": error, "detail": detail})


async def run_dataset(
    dataset: Dataset,
    body: QueryBody,
    *,
    db: Any,
    operator: str | None,
    disconnected: Any = None,
) -> JSONResponse | dict[str, Any]:
    """Validate, execute and check one read. ``disconnected`` is an async predicate, when known."""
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


def dataset_router(datasets: Sequence[Dataset]) -> APIRouter:
    """The dataset operations. With no datasets configured the router is empty — no operation
    exists to call, rather than one that answers an empty list."""
    router = APIRouter()
    if not datasets:
        return router
    by_id = {dataset.id: dataset for dataset in datasets}
    discovery = discovery_payload(datasets)

    @router.get("/api/analytics/datasets", dependencies=[Depends(require_launcher_read)])
    async def api_analytics_datasets() -> dict[str, Any]:
        return discovery

    @router.post("/api/analytics/datasets/{dataset_id}/query", dependencies=[Depends(require_launcher_read)])
    async def api_analytics_dataset_query(
        request: Request,
        dataset_id: str,
        body: QueryBody,
        operator: str | None = Query(None, max_length=512),
    ) -> Any:
        dataset = by_id.get(dataset_id)
        if dataset is None:
            return _error(404, "unknown_dataset", "unknown dataset")
        return await run_dataset(
            dataset,
            body,
            db=getattr(request.app.state, "db", None),
            operator=operator,
            disconnected=request.is_disconnected,
        )

    return router
