"""A v1 application's own HTTP routes, lifted off its ``RagbitsAPI`` and onto a ragbits app.

``serve_chat_interface`` mounts the chat. A real v1 deployment is more than that: it subclasses
``RagbitsAPI`` and registers its own endpoints — saved questions, scheduled tasks, a tools catalog,
release notes — as decorators on ``self.app`` inside ``__init__``. Those endpoints are what the
app's own frontend is built on, and without them a mounted v1 app is a chat and nothing else.

There is no v1 seam that hands them over: ``RagbitsAPI.__init__`` builds a whole FastAPI server —
its own lifespan, auth backend, v1 UI mount and a ``/{full_path:path}`` catch-all — and the routes
live inside it. So :func:`v1_routes` takes the built application and lifts the routes out, leaving
the server behind:

    from ragbits.chat.api import RagbitsAPI
    from rb2.adapters.ragbits import serve_chat_interface, v1_routes

    api = MyV1App(chat_interface=MyChat)      # the v1 application, constructed as usual
    app = rb2.create_app()
    serve_chat_interface(app, api.chat_interface)
    app.use_router(v1_routes(api))

**Identity is not translated.** Every harvested route keeps the dependencies it was written with,
so a route that resolves a user from v1's auth backend still does exactly that — ragbits will not
quietly substitute its own principal for one the route never asked for. A route that *wants* ragbits's
identity should depend on ``rb2.auth.dependency.get_principal`` explicitly. This is the one place
where being helpful would be dangerous: silently rebinding an authorization dependency is how a
route ends up trusting the wrong user.

Collisions are the caller's to resolve, and ``RagbitsApp.use_router`` refuses to build an app that has
any — ragbits already serves ``/api/conversations``, ``/api/feedback`` and friends, and a v1 app that
implemented its own versions of those will hit it. Pass a ``prefix``, or drop the route.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter
from fastapi.routing import APIRoute
from starlette.routing import Mount

logger = logging.getLogger("serve")

#: v1's **own** server endpoints, which ragbits serves itself and must not receive copies of.
#: Verified against ``ragbits/chat/api.py`` (1.6.2). The catch-all is the dangerous one: harvested
#: onto a ragbits app it would swallow every path the SPA mount exists to serve.
V1_SERVER_ROUTES = frozenset(
    {
        "/api/chat",
        "/api/config",
        "/api/feedback",
        "/api/upload",
        "/api/user",
        "/api/theme",
        "/api/auth/login",
        "/api/auth/logout",
        "/api/auth/authorize/{provider}",
        "/api/auth/callback/{provider}",
        "/{full_path:path}",
    }
)


def v1_routes(api: Any, *, exclude: set[str] | None = None) -> APIRouter:
    """The application's own routes as a router, with v1's server endpoints filtered out.

    ``api`` is a constructed ``RagbitsAPI`` (or subclass). ``exclude`` adds paths to drop beyond
    :data:`V1_SERVER_ROUTES` — the escape hatch for an app whose route collides with ragbits's and
    which would rather drop it than move it behind a prefix.

    Only ``APIRoute`` entries are carried. A ``Mount`` — v1's UI, or an app's own ``StaticFiles``
    such as a ``/mkdocs`` directory — is not a router route and cannot ride an ``APIRouter``; those
    are logged and skipped, and the application attaches them to ``app.fastapi()`` itself.
    """
    skip = V1_SERVER_ROUTES | (exclude or set())
    router = APIRouter()
    kept: list[str] = []
    mounts: list[str] = []

    for route in getattr(api, "app", None).routes if getattr(api, "app", None) is not None else []:
        if not isinstance(route, APIRoute):
            # Mounts are worth telling the operator about (they must be attached by hand); the
            # bare Starlette routes FastAPI adds for its own docs (/openapi.json, /docs, /redoc)
            # are not sub-applications and are dropped silently — ragbits serves its own.
            if isinstance(route, Mount):
                mounts.append(route.path)
            continue
        if route.path in skip:
            continue
        router.routes.append(route)
        kept.append(route.path)

    if mounts:
        logger.info(
            "v1_routes: skipped %d mounted sub-application(s) (%s) — attach them to app.fastapi() "
            "directly; a Mount cannot ride an APIRouter",
            len(mounts),
            ", ".join(sorted(set(mounts))),
        )
    logger.info("v1_routes: carried %d route(s) off %s", len(kept), type(api).__name__)
    return router
