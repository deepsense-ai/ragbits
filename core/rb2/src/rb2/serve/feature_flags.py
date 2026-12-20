"""The HTTP side of runtime feature flags: the route gate and the console's surface.

A flagged extension's routers are included with :func:`route_gate` as a dependency, so a request
to any of its routes answers ``404`` while it is switched off — the same answer as a route that was
never mounted, which is what an extension that is off should look like from outside.

The console reads and switches flags through two launcher-only routes, relayed by the launcher
under the operator's console permissions:

    GET  /api/console/features         flag states and optional panels for enabled extensions.
    PUT  /api/console/features/{id}    ``{"enabled": bool, "updated_by": str?}`` — switch one.

``updated_by`` is stamped by the launcher from the operator's session, never by the browser; the
token check is what makes it trustworthy here.

Beside them, the launcher reads what the flags resulted in:

    GET  /api/console/feature-config   ``{"features": {id: payload}}`` — the feature config with
                                       the flags applied, under ``features-read``.

It is core's, not a channel's: served on every server whatever channels the application added, so
the console sees an agent's features whether or not it serves the web channel's ``/api/config``.
Both read :meth:`~rb2.core.runtime.AgentRuntime.current_feature_config`, so the two cannot drift.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.requests import HTTPConnection
from pydantic import BaseModel, Field

from rb2.core.extension import EXTENSION_ID_RE
from rb2.core.feature_flags import UnknownFeatureFlag
from rb2.core.theme import console_theme_payload, split_theme_name, themes_of

from .launcher import launcher_only

#: Launcher token scopes: reading the flags, and switching one. Two, because seeing what is
#: switched and switching it are two console permissions (``features.read`` / ``features.manage``).
SCOPE_FEATURES_READ = "features-read"
SCOPE_FEATURES_MANAGE = "features-manage"


def route_gate(extension_id: str) -> Callable[[HTTPConnection], Awaitable[None]]:
    """A router dependency answering ``404`` while ``extension_id`` is switched off."""

    async def gate(connection: HTTPConnection) -> None:
        runtime = connection.app.state.runtime
        if not await runtime.feature_enabled(extension_id):
            raise HTTPException(status_code=404, detail="Not Found")

    return gate


class FeatureSwitch(BaseModel):
    enabled: bool = Field(strict=True)
    updated_by: str | None = Field(default=None, max_length=320)


def feature_flags_router() -> APIRouter:
    """The console's read and switch routes, launcher-only."""
    router = APIRouter(prefix="/api/console/features", tags=["console"])

    @router.get("", dependencies=[Depends(launcher_only(SCOPE_FEATURES_READ))])
    async def list_features(request: Request) -> dict:
        runtime = request.app.state.runtime
        states = await runtime.feature_flag_states()
        # Base panels on this listing's flag snapshot, even if a switch arrived during the read.
        off = {state.id for state in states if not state.enabled}
        off.update(name for name, config in runtime.feature_config().items() if config.get("enabled") is False)
        panels = {
            name: extension.console.panel
            for name, extension in runtime.extensions.items()
            if extension.console.panel and name not in off
        }
        payload: dict = {"features": [state.to_payload() for state in states]}
        if panels:
            payload["panels"] = panels
        return payload

    @router.put("/{extension_id}", dependencies=[Depends(launcher_only(SCOPE_FEATURES_MANAGE))])
    async def switch_feature(extension_id: str, body: FeatureSwitch, request: Request) -> dict:
        if not EXTENSION_ID_RE.fullmatch(extension_id):
            raise HTTPException(status_code=404, detail="no such feature flag")
        try:
            state = await request.app.state.runtime.set_feature_enabled(extension_id, body.enabled, by=body.updated_by)
        except UnknownFeatureFlag:
            raise HTTPException(status_code=404, detail="no such feature flag") from None
        return state.to_payload()

    return router


def feature_config_router(*, withhold_conversations: bool = False, console_theme: str | None = None) -> APIRouter:
    """The launcher's read of the feature config, launcher-only.

    ``console.conversations`` says whether this host serves the console conversation content —
    ``"served"``, or ``"withheld"`` once the application called ``withhold_conversations()``.
    ``theme`` is the look the console wears for this project: present only
    when ``console_theme`` names a theme the server resolved (an added theme not switched off).
    ``themes`` lists every resolved theme the same way — what the console's theme menu offers an
    operator in place of the project's pick; each is offered following the OS when it
    has a dark half, light otherwise."""
    router = APIRouter(tags=["console"])
    console = {"conversations": "withheld" if withhold_conversations else "served"}

    @router.get("/api/console/feature-config", dependencies=[Depends(launcher_only(SCOPE_FEATURES_READ))])
    async def feature_config(request: Request) -> dict:
        runtime = request.app.state.runtime
        payload: dict = {
            "features": await runtime.current_feature_config(),
            "console": console,
            "permissions": [
                {
                    "id": permission.id,
                    "label": permission.label,
                    "help": permission.help,
                    "group": extension.id,
                    "scopable": True,
                }
                for extension in runtime.extensions.values()
                for permission in extension.console_permissions
            ],
        }
        themes = themes_of(runtime.extensions)
        if console_theme is not None:
            base, scheme = split_theme_name(console_theme)
            theme = themes.get(base)
            if theme is not None:
                payload["theme"] = console_theme_payload(base, theme, scheme)
        payload["themes"] = [console_theme_payload(theme_id, theme, "system") for theme_id, theme in themes.items()]
        return payload

    return router
