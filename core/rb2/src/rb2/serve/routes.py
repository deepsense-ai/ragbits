"""The server's HTTP route inventory: one walk over a route list, two conflict policies over it.

Two build-time guards read the routes a server serves, and they ask different questions:

- **collision** (``rb2.serve.app``) — does an application router or a channel register a
  *method and path* the server already serves? FastAPI matches in registration order, so the
  second of the pair would silently never run. Keyed by :func:`route_key`.
- **shadowing** (``rb2.serve.mounts``) — does a mount claim a *namespace* some route already
  lives under? Order alone would leave that mount partly dead. Tested by :func:`mount_claims`.

The two are not one set-membership check: a collision is per method, a shadow is per prefix
whatever the method. What they share is the walk (:func:`http_routes`) and the parameter
erasure, which live here so the two guards cannot drift into seeing different servers.

The inventory is read from the route list when a guard runs, never kept alongside it: a channel
registers its routes on the app directly, so a registry maintained next to the app would be stale
by the time a later guard consulted it.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any

from fastapi.routing import APIRoute
from starlette.routing import Route

_PARAMETER = re.compile(r"\{[^}]*\}")


@dataclass(frozen=True)
class HttpRoute:
    """One HTTP route as served: its full path (include-time prefixes applied, parameter names and
    converters kept) and the methods it declares, as the route declares them."""

    path: str
    methods: tuple[str, ...]
    #: A FastAPI ``APIRoute``. Only those take part in the collision guard; a plain Starlette
    #: ``Route`` still occupies a namespace, so it takes part in the shadowing guard.
    api: bool


def http_routes(routes: Sequence[Any], prefix: str = "") -> Iterator[HttpRoute]:
    """Every HTTP route in ``routes``, in registration order, included routers descended into.

    ``include_router`` does not always flatten: FastAPI 0.140 keeps each inclusion as an
    ``_IncludedRouter`` wrapper holding the original router, so a plain ``isinstance(route,
    APIRoute)`` scan of ``app.routes`` sees only the routes declared with a decorator — it misses
    auth, shares and *every* extension. Both shapes are handled so this does not quietly go blind
    again on a version bump.

    Deliberately limited to HTTP routes: WebSocket routes and sub-application mounts (the web
    channel's SPA catch-all, the application's own mounts) are invisible here, so neither guard
    covers them. Today that is exact — ragbits registers no WebSocket routes, and every mount comes
    after the routes: the SPA catch-all is registered by the channel *after* the application's
    routers, and the application's mounts are inserted ahead of that catch-all, last of all. If a
    mount ever moves ahead of the application's routers (or a WebSocket route appears), extend this
    walk before relying on either guard for it.
    """
    for route in routes:
        if isinstance(route, APIRoute):
            yield HttpRoute(f"{prefix}{route.path}", tuple(route.methods or ()), api=True)
            continue
        if isinstance(route, Route):
            yield HttpRoute(f"{prefix}{route.path}", tuple(route.methods or ()), api=False)
            continue
        inner = getattr(route, "original_router", None)
        if inner is not None:
            # The router's own prefix is already baked into its routes' paths; the include-time
            # prefix is not, so it is carried down.
            context_prefix = getattr(getattr(route, "include_context", None), "prefix", "") or ""
            yield from http_routes(inner.routes, f"{prefix}{context_prefix}")


def api_endpoints(routes: Sequence[Any], prefix: str = "") -> Iterator[tuple[str, str]]:
    """The (path, method) pairs the collision guard compares: every method of every ``APIRoute``."""
    for route in http_routes(routes, prefix):
        if route.api:
            for method in route.methods:
                yield route.path, method


def route_key(path: str, method: str) -> tuple[str, str]:
    """A route's identity for collision purposes: method + path with parameter *names* erased.

    ``/api/share-links/{id}`` and ``/api/share-links/{token}`` are different strings
    that match the same URL, and FastAPI resolves such a pair by registration order — the second is
    simply dead. Comparing raw paths would wave that through, which is the exact failure this check
    exists to prevent. A converter is erased with the name (``{id:int}`` keys as ``{id}`` does).
    """
    return method.upper(), _PARAMETER.sub("{}", path)


def mount_claims(mount_path: str, route_path: str) -> bool:
    """Whether a mount at ``mount_path`` claims the namespace ``route_path`` lives under.

    A path parameter stands for one concrete segment (``x``), so ``/docs/{page}`` lives under
    ``/docs`` whatever the method. Mount paths are already canonical (``normalize_mount_path``).
    """
    template = _PARAMETER.sub("x", route_path)
    return template == mount_path or template.startswith(mount_path + "/")
