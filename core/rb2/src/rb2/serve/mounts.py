"""Application mounts: ASGI sub-applications and static sites an application serves under a path.

An application is usually more than its agents — a built documentation site, an MCP server per
tool family, a voice bot's endpoint — and those are whole ASGI applications, not ``APIRouter``
routes. ``RagbitsApp.use_router`` covers the routes (ADR 0019); this module covers the mounts (ADR
0111): the application declares *what* is served *where*, and the framework owns the three things
that used to be reimplemented, wrongly, per application:

- **order** — a mount sits after every HTTP route (ragbits's, the application's, the channels')
  and ahead of the web channel's SPA catch-all, so an API route always wins the match and the
  catch-all only sees what no mount claimed. Among the mounts, the most specific path is
  registered first, so ``/mcp/agents`` is reachable next to ``/mcp``;
- **reachability** — a mount's bare path (``/docs``) redirects to its root (``/docs/``), which is
  what Starlette's router does on its own until a catch-all shadows it;
- **lifespan** — a mounted Starlette application's lifespan is entered inside ragbits's own, after
  the database, runtime and extension lifespans are up, and unwound in reverse.

Nothing here is discovered: a mount exists because the application's main file declared it.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import RedirectResponse
from starlette.routing import Mount as StarletteMount
from starlette.routing import Route
from starlette.types import ASGIApp

logger = logging.getLogger("serve")

#: A mount's lifespan: given the mounted application, an async context manager held open for the
#: server's lifetime. ``mount()`` derives one from a Starlette application's own
#: ``router.lifespan_context`` unless told otherwise.
LifespanFactory = Callable[[Any], AbstractAsyncContextManager[Any]]

_PATH_SHAPE = re.compile(r"^(/[A-Za-z0-9._~-]+)+$")
_REDIRECTED_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")


def normalize_mount_path(path: str) -> str:
    """One canonical spelling for a mount path: leading slash, no trailing slash, no parameters.

    ``/`` is refused — the root is the SPA catch-all's, and an application that wants a
    different front page serves a frontend through ``set_frontend``. A path parameter
    (``/docs/{version}``) is refused because a mount is a namespace, not a route: Starlette
    would accept it, and then every request under it would need the parameter to resolve.
    """
    if not isinstance(path, str):
        raise TypeError(f"mount path must be a str, got {type(path).__name__}")
    candidate = path.rstrip("/") if path != "/" else path
    if candidate == "/" or candidate == "":
        raise ValueError("a mount path cannot be '/': the root is the frontend's; mount under a prefix such as '/docs'")
    if _PATH_SHAPE.fullmatch(candidate) is None:
        raise ValueError(
            f"invalid mount path {path!r}: a mount path is one or more '/segment' parts made of letters, digits, "
            "'.', '_', '~' or '-' — no query, no parameters, no trailing slash"
        )
    return candidate


def _starlette_lifespan(app: Any) -> LifespanFactory | None:
    """The lifespan a Starlette (or FastAPI) application carries, or ``None`` for a bare ASGI callable.

    Starlette's ``Mount`` never forwards lifespan events to what it mounts, so a mounted
    application's startup (an MCP server's session manager, for one) simply never runs unless the
    host enters it. This is the seam that makes it run.
    """
    router = getattr(app, "router", None)
    context = getattr(router, "lifespan_context", None)
    if context is None or not callable(context):
        return None
    return context


@dataclass(frozen=True)
class Mount:
    """One ASGI application served under ``path``, with the lifespan ragbits enters for it."""

    path: str
    app: ASGIApp
    name: str
    lifespan: LifespanFactory | None = None

    @property
    def specificity(self) -> int:
        return self.path.count("/")

    def starlette(self) -> StarletteMount:
        return StarletteMount(self.path, app=self.app, name=self.name)

    def redirect(self) -> Route:
        """``GET /docs`` → ``/docs/`` (query kept). Starlette's own ``redirect_slashes`` does
        this when nothing else matches; the SPA catch-all always matches, so the redirect is
        registered explicitly, ahead of it."""
        root = self.path + "/"

        async def to_root(request: Request) -> RedirectResponse:
            return RedirectResponse(url=request.url.replace(path=root))

        # Method-agnostic, the way Starlette's own slash redirect is: an MCP client that POSTs to
        # the bare path gets a 307 and re-POSTs to the root. (A function route with no methods
        # would answer GET alone.)
        return Route(self.path, to_root, methods=list(_REDIRECTED_METHODS), name=f"{self.name}:root")


@dataclass(frozen=True)
class StaticSite:
    """A directory of built files to serve under ``path`` — a documentation site, typically.

    Resolved at build (``RagbitsApp.fastapi()``), not at declaration: whether the directory exists
    is a property of the deployment, and the same policy as ``set_frontend`` applies — a
    ``required`` site that is missing fails the boot naming the path, an optional one is skipped
    with a warning and the path stays unclaimed.
    """

    path: str
    directory: Path
    name: str
    html: bool = True
    required: bool = True

    def resolve(self) -> Mount | None:
        from starlette.staticfiles import StaticFiles

        if not self.directory.is_dir():
            if self.required:
                raise RuntimeError(
                    f"static site {self.name!r} at {self.path}: directory {self.directory} does not exist "
                    "(build it before starting the server, or declare it with required=False to skip it when absent)"
                )
            logger.warning(
                "static site %r at %s: directory %s not found; not mounted", self.name, self.path, self.directory
            )
            return None
        return Mount(self.path, StaticFiles(directory=str(self.directory), html=self.html), self.name)


@dataclass
class MountRegistry:
    """What one application declared, in declaration order; resolved once at build."""

    declared: list[Mount | StaticSite] = field(default_factory=list)

    def _refuse_taken(self, path: str, name: str) -> None:
        for entry in self.declared:
            if entry.path == path:
                raise ValueError(f"mount path {path!r} is already declared (by {entry.name!r})")
            if entry.name == name:
                raise ValueError(f"mount name {name!r} is already declared (at {entry.path!r})")

    def add(
        self, path: str, app: ASGIApp, *, name: str | None = None, lifespan: LifespanFactory | bool = True
    ) -> Mount:
        canonical = normalize_mount_path(path)
        if not callable(app):
            raise TypeError(f"mount() takes an ASGI application, got {type(app).__name__}")
        label = name or canonical.strip("/").replace("/", ".")
        self._refuse_taken(canonical, label)
        if lifespan is True:
            factory = _starlette_lifespan(app)
        elif lifespan is False:
            factory = None
        elif callable(lifespan):
            factory = lifespan
        else:
            raise TypeError("lifespan must be True (the mounted app's own), False (none) or a callable")
        mount = Mount(canonical, app, label, factory)
        self.declared.append(mount)
        return mount

    def add_static(
        self, path: str, directory: str | Path, *, name: str | None = None, html: bool = True, required: bool = True
    ) -> StaticSite:
        canonical = normalize_mount_path(path)
        label = name or canonical.strip("/").replace("/", ".")
        self._refuse_taken(canonical, label)
        site = StaticSite(canonical, Path(directory), label, html=html, required=required)
        self.declared.append(site)
        return site

    def resolve(self) -> list[Mount]:
        """Every mount that is actually served, declaration order kept; a skipped optional
        static site is simply absent."""
        resolved: list[Mount] = []
        for entry in self.declared:
            mount = entry.resolve() if isinstance(entry, StaticSite) else entry
            if mount is not None:
                resolved.append(mount)
        return resolved


def ordered(mounts: Sequence[Mount]) -> list[Mount]:
    """Registration order: the most specific path first, declaration order among equals.

    Starlette matches mounts in registration order and a mount claims everything beneath its
    path, so ``/mcp`` declared before ``/mcp/agents`` would swallow the latter's requests and
    answer them with its own 404. The framework orders, so the application cannot get this
    wrong by declaring in the natural order.
    """
    return sorted(mounts, key=lambda mount: -mount.specificity)


def _http_route_paths(routes: Sequence[Any]) -> Iterator[str]:
    """Every HTTP route path the server serves, included routers descended into (the same walk
    the route-collision guard in ``rb2.serve.app`` does, paths only)."""
    from fastapi.routing import APIRoute

    for route in routes:
        if isinstance(route, APIRoute):
            yield route.path
            continue
        if isinstance(route, Route):
            yield route.path
            continue
        inner = getattr(route, "original_router", None)
        if inner is not None:
            prefix = getattr(getattr(route, "include_context", None), "prefix", "") or ""
            yield from (f"{prefix}{path}" for path in _http_route_paths(inner.routes))


def refuse_shadowed(mounts: Sequence[Mount], route_paths: Sequence[str]) -> None:
    """A mount may not claim a namespace the server already serves routes under.

    Order alone would make such a mount *partly* dead — ``/api/config`` keeps resolving to its
    route while ``/api/anything-else`` falls to the mount — which is the kind of half-working
    server that is discovered in production. Refused at build instead, naming both sides.
    """
    conflicts: list[str] = []
    for mount in mounts:
        prefix = mount.path + "/"
        for path in route_paths:
            template = re.sub(r"\{[^}]*\}", "x", path)
            if template == mount.path or template.startswith(prefix):
                conflicts.append(f"{mount.path}  (route {path})")
    if conflicts:
        listed = "\n  ".join(sorted(set(conflicts)))
        raise ValueError(
            f"these mounts claim a path this server already serves routes under:\n  {listed}\n"
            "A mount is a namespace: choose a path no route lives under (e.g. '/docs', '/mcp')."
        )


def attach_mounts(app: Any, mounts: Sequence[Mount]) -> list[Mount]:
    """Register ``mounts`` on a built FastAPI ``app``, after every route and ahead of the
    catch-all. Returns them in the order they were registered.

    Called once, last of all the build steps: every HTTP route — ragbits's, the application's, the
    channels' — is on the app by then, so the shadowing check sees the whole server, and the web
    channel's SPA (a ``Mount`` at ``""``) is the only thing the mounts must precede. They are
    inserted ahead of it rather than appended, which is the one place order is decided.
    """
    if not mounts:
        return []
    routes = app.router.routes
    refuse_shadowed(mounts, list(_http_route_paths(routes)))
    placed = ordered(mounts)
    catch_all = next(
        (index for index, route in enumerate(routes) if isinstance(route, StarletteMount) and route.path == ""),
        len(routes),
    )
    inserted: list[Any] = []
    for mount in placed:
        inserted.append(mount.redirect())
        inserted.append(mount.starlette())
    routes[catch_all:catch_all] = inserted
    for mount in placed:
        logger.info("mounted %r at %s/", mount.name, mount.path)
    return placed
