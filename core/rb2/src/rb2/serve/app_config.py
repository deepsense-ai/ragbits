"""The serving side of the app config: the extension ``RagbitsApp.set_app_config`` adds, and
the console's routes over it.

The console reads and changes the values through three launcher-only routes, relayed by the
launcher under the operator's console permissions (``config.read`` / ``config.manage``):

    GET    /api/console/config          every field: its group, value, default, where the value came
                                        from, whether it is editable; and the groups, in order. A
                                        secret says only whether it is set.
    PUT    /api/console/config/{name}   ``{"value": ..., "updated_by": str?}`` — an editable field's
                                        console value, validated against its annotation.
    DELETE /api/console/config/{name}   forget it: the field is back to its environment variable or
                                        its default.

``updated_by`` is stamped by the launcher from the operator's session, never by the browser.

While the server runs, the extension's lifespan keeps the config's console values current (loaded at
start, re-read on a TTL). ASGI middleware installs it as the first answer ``rb2.config.setting`` gives, so a field
bound to one of ragbits's own settings is what ragbits reads for it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.types import ASGIApp, Receive, Scope, Send

from rb2.config import install_setting_source
from rb2.core.app_config import (
    APP_CONFIG_ID,
    CONSOLE_VALUE_TTL_S,
    FIELD_PATH_RE,
    SCHEMA,
    AppConfig,
    AppConfigError,
    NotEditable,
    UnknownField,
    clear_console_value,
    describe,
    describe_field,
    describe_groups,
    editable_field,
    refresh,
    reload,
    set_console_value,
    setting_source,
)
from rb2.core.extension import Data, Extension, Server, ServerContext
from rb2.db import Database

from .launcher import launcher_only

logger = logging.getLogger(__name__)

#: Launcher token scopes: reading the app config, and changing an editable value. Two, because
#: seeing a value and changing it are two console permissions (``config.read`` / ``config.manage``).
SCOPE_CONFIG_READ = "config-read"
SCOPE_CONFIG_MANAGE = "config-manage"


class ConsoleValueBody(BaseModel):
    """What the launcher relays: the operator's value, and who they are."""

    model_config = ConfigDict(extra="forbid")

    value: Any
    updated_by: str | None = Field(default=None, max_length=320)


def _database(request: Request) -> Database:
    db = getattr(request.app.state, "db", None)
    if db is None:
        raise HTTPException(status_code=503, detail="the server's database is not open")
    return db


def _editable(config: AppConfig, name: str) -> None:
    """Refuse, before any write, a name that is not an editable field: 404 for none, 409 for a field
    the class did not mark ``Editable``."""
    if not FIELD_PATH_RE.fullmatch(name):
        raise HTTPException(status_code=404, detail="no such config field")
    try:
        editable_field(config, name)
    except UnknownField:
        raise HTTPException(status_code=404, detail="no such config field") from None
    except NotEditable:
        raise HTTPException(status_code=409, detail=f"{name} is not editable from the console") from None


def app_config_router(config: AppConfig) -> APIRouter:
    """The console's routes over ``config``, launcher-only."""
    router = APIRouter(prefix="/api/console/config", tags=["console"])

    @router.get("", dependencies=[Depends(launcher_only(SCOPE_CONFIG_READ))])
    async def list_values(db: Database = Depends(_database)) -> dict:
        await refresh(config, db)
        return {"config": type(config).__name__, "groups": describe_groups(config), "fields": describe(config)}

    @router.put("/{name}", dependencies=[Depends(launcher_only(SCOPE_CONFIG_MANAGE))])
    async def set_value(name: str, body: ConsoleValueBody, db: Database = Depends(_database)) -> dict:
        _editable(config, name)
        try:
            await set_console_value(config, db, name, body.value, by=body.updated_by)
        except AppConfigError as error:
            raise HTTPException(status_code=422, detail=str(error)) from None
        logger.info("app config %s set from the console by %s", name, body.updated_by or "an operator")
        return describe_field(config, name)

    @router.delete("/{name}", dependencies=[Depends(launcher_only(SCOPE_CONFIG_MANAGE))])
    async def reset_value(name: str, db: Database = Depends(_database)) -> dict:
        _editable(config, name)
        await clear_console_value(config, db, name)
        logger.info("app config %s reset from the console", name)
        return describe_field(config, name)

    return router


async def _keep_current(config: AppConfig, db: Database) -> None:
    """Re-read the console values every TTL, so an edit made through another instance sharing the
    database reaches a reader here that never awaits (an attribute read is synchronous)."""
    while True:
        await asyncio.sleep(CONSOLE_VALUE_TTL_S)
        try:
            await refresh(config, db)
        except Exception:  # noqa: BLE001 — a failed re-read keeps the last values, and says so
            logger.warning("could not re-read the app config's console values", exc_info=True)


class AppSettingsMiddleware:
    """Bind settings to the whole ASGI call, including streaming and lifespan tasks."""

    def __init__(self, app: ASGIApp, config: AppConfig | None) -> None:
        self.app = app
        self.source = setting_source(config) if config is not None else None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        reset = install_setting_source(self.source)
        try:
            await self.app(scope, receive, send)
        finally:
            reset()


def app_config_extension(config: AppConfig) -> Extension:
    """The extension that serves ``config``: its table, the console's routes, and the lifespan that
    keeps its console values current. AppSettingsMiddleware binds the server's settings."""

    @contextlib.asynccontextmanager
    async def lifespan(ctx: ServerContext) -> AsyncIterator[AppConfig]:
        await reload(config, ctx.db)
        task = asyncio.create_task(_keep_current(config, ctx.db), name="app-config-refresh")
        try:
            yield config
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    return Extension(
        APP_CONFIG_ID,
        data=Data(schema=SCHEMA),
        server=Server(routers=(app_config_router(config),), lifespan=lifespan),
    )
