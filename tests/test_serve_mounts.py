"""Application mounts (ADR 0111): placement, reachability, conditional sites and lifespan chaining.

The framework owns where a mount lands (after every route, ahead of the SPA catch-all, most
specific first), that its bare path redirects to its root, that a missing static site is a boot
error or a skipped mount by declaration, and that a mounted app's lifespan runs inside ragbits's
and unwinds in reverse — the things the HostApp app used to reimplement by moving routes around.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import rb2
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from rb2.core.extension import Extension
from rb2.core.registration import clear_registry
from rb2.serve.mounts import Mount, MountRegistry, attach_mounts, normalize_mount_path, ordered
from rb2.web import WebChannel
from starlette.applications import Starlette
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Mount as StarletteMount
from starlette.routing import Route


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    clear_registry()
    for name in (
        "RAGBITS_DISABLE_EXTENSIONS",
        "RAGBITS_AGGREGATE_URL",
        "RAGBITS_AGGREGATE_TOKEN",
        "RAGBITS_FRONTEND_DIST",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BASE_URL", "http://localhost:8000")
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", "")
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    yield
    clear_registry()


def _sub_app(label: str, events: list[str] | None = None) -> Starlette:
    """A Starlette sub-application that answers with its label and records its lifespan."""

    @asynccontextmanager
    async def lifespan(app):
        if events is not None:
            events.append(f"{label}:enter")
        try:
            yield
        finally:
            if events is not None:
                events.append(f"{label}:exit")

    async def who(request):
        return JSONResponse({"app": label, "path": request.url.path})

    async def post(request):
        return JSONResponse({"app": label, "method": "POST"})

    return Starlette(
        routes=[Route("/", who), Route("/", post, methods=["POST"]), Route("/{rest:path}", who)], lifespan=lifespan
    )


def _spa(tmp_path: Path) -> Path:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><title>spa</title>")
    return dist


# --- the path contract -------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/docs", "/docs/", "/mcp/agents", "/a.b_c~d-e"])
def test_mount_paths_normalize_to_one_spelling(path):
    assert normalize_mount_path(path) == path.rstrip("/")


@pytest.mark.parametrize("path", ["/", "", "docs", "/docs?x=1", "/docs/{version}", "/docs//x", "/docs x"])
def test_mount_paths_that_are_not_a_namespace_are_refused(path):
    with pytest.raises(ValueError):
        normalize_mount_path(path)


def test_registry_refuses_a_path_or_name_declared_twice():
    registry = MountRegistry()
    registry.add("/docs", _sub_app("a"))
    with pytest.raises(ValueError, match="already declared"):
        registry.add("/docs/", _sub_app("b"))
    with pytest.raises(ValueError, match="already declared"):
        registry.add_static("/other", ".", name="docs")


def test_mount_takes_an_asgi_app_and_a_lifespan_choice():
    registry = MountRegistry()
    with pytest.raises(TypeError, match="ASGI application"):
        registry.add("/x", "not-an-app")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="lifespan"):
        registry.add("/x", _sub_app("x"), lifespan="yes")  # type: ignore[arg-type]

    sub = _sub_app("s")
    assert registry.add("/starlette", sub).lifespan is sub.router.lifespan_context
    assert registry.add("/bare", sub, lifespan=False).lifespan is None

    async def plain(scope, receive, send):  # a bare ASGI callable carries no lifespan to derive
        pass

    assert registry.add("/asgi", plain).lifespan is None

    @asynccontextmanager
    async def mine(app):
        yield

    assert registry.add("/custom", plain, lifespan=mine).lifespan is mine


# --- placement and ordering --------------------------------------------------------------------


def test_the_most_specific_mount_is_registered_first_whatever_the_declaration_order():
    root, agents, tools = (Mount(p, _sub_app(p), p) for p in ("/mcp", "/mcp/agents", "/mcp/agents/tools"))
    assert [m.path for m in ordered([root, agents, tools])] == ["/mcp/agents/tools", "/mcp/agents", "/mcp"]
    # equally specific paths keep declaration order
    a, b = Mount("/b", _sub_app("b"), "b"), Mount("/a", _sub_app("a"), "a")
    assert [m.path for m in ordered([a, b])] == ["/b", "/a"]


def test_mounts_land_after_every_route_and_ahead_of_the_spa_catch_all(tmp_path: Path, db_conn):
    """Declared in the natural (wrong) order — root before its sub-path, and the app's own
    router alongside — every mount is reachable, the SPA still answers everything else, and
    an API route is never shadowed by a mount."""
    router = APIRouter()

    @router.get("/api/app/ping")
    async def ping() -> dict:
        return {"pong": True}

    app = (
        rb2.create_app()
        .add_channel(WebChannel().set_frontend(_spa(tmp_path)))
        .use_router(router)
        .mount("/mcp", _sub_app("root"))
        .mount("/mcp/agents", _sub_app("agents"))
    )
    server = app.fastapi(db=db_conn, extensions={"web": app.channel("web").extension()})

    mounts = [route for route in server.router.routes if isinstance(route, StarletteMount)]
    assert [m.path for m in mounts] == ["/mcp/agents", "/mcp", ""]  # most specific first, the SPA last
    first_mount = next(i for i, r in enumerate(server.router.routes) if isinstance(r, StarletteMount))
    assert all(not isinstance(r, StarletteMount) for r in server.router.routes[:first_mount])

    with TestClient(server) as client:
        assert client.get("/mcp/agents/x").json()["app"] == "agents"
        assert client.get("/mcp/other").json()["app"] == "root"
        assert client.get("/api/app/ping").json() == {"pong": True}
        assert client.get("/api/config").status_code == 200
        assert "spa" in client.get("/anything/else").text
        assert "spa" in client.get("/").text


def test_a_nested_client_route_gets_a_base_that_points_back_at_the_shell(tmp_path: Path, db_conn):
    """The build's asset URLs are relative, so a deep link (``/conversation/{id}``) must carry a
    ``<base>`` back to the mount — one ``../`` per nested segment — or its script never loads.
    The root and a one-segment route need none; a real missing asset stays a 404."""
    app = rb2.create_app().add_channel(WebChannel().set_frontend(_spa(tmp_path)))
    server = app.fastapi(db=db_conn, extensions={"web": app.channel("web").extension()})
    with TestClient(server) as client:
        assert "<base" not in client.get("/").text
        assert "<base" not in client.get("/settings").text
        assert '<base href="../">' in client.get("/conversation/abc").text
        assert '<base href="../../">' in client.get("/teams/demo/members").text
        assert client.get("/conversation/assets/missing.js").status_code == 404


def test_a_bare_mount_path_redirects_to_its_root_even_behind_the_spa(tmp_path: Path, db_conn):
    app = rb2.create_app().add_channel(WebChannel().set_frontend(_spa(tmp_path))).mount("/mcp", _sub_app("root"))
    server = app.fastapi(db=db_conn, extensions={"web": app.channel("web").extension()})
    with TestClient(server) as client:
        hop = client.get("/mcp?x=1", follow_redirects=False)
        assert hop.status_code == 307
        assert hop.headers["location"].endswith("/mcp/?x=1")
        # 307 keeps the method: an MCP client that POSTs to the bare path lands on the root as a POST.
        assert client.post("/mcp", follow_redirects=True).json() == {"app": "root", "method": "POST"}


def test_a_mount_under_a_served_route_namespace_is_refused_at_build(db_conn):
    app = rb2.create_app().mount("/api", _sub_app("shadow"))
    with pytest.raises(ValueError, match=r"/api  \(route /api/config\)"):
        app.fastapi(db=db_conn, extensions={"web": WebChannel().extension()})

    router = APIRouter()

    @router.get("/tools/{name}")
    async def tool(name: str) -> dict:
        return {"name": name}

    app = rb2.create_app().use_router(router).mount("/tools", _sub_app("shadow"))
    with pytest.raises(ValueError, match=r"/tools  \(route /tools/\{name\}\)"):
        app.fastapi(db=db_conn, extensions={"web": WebChannel().extension()})


def test_fastapis_own_docs_path_is_a_served_namespace_too(db_conn):
    """``/docs`` is the Swagger UI FastAPI serves on every app; a documentation site goes under
    another prefix, and the guard says so rather than letting the two fight."""
    app = rb2.create_app().mount("/docs", _sub_app("site"))
    with pytest.raises(ValueError, match=r"/docs  \(route /docs\)"):
        app.fastapi(db=db_conn, extensions={})


def test_attach_mounts_on_a_bare_app_without_a_catch_all_appends():
    app = FastAPI()
    placed = attach_mounts(app, [Mount("/manual", _sub_app("manual"), "manual")])
    assert [m.path for m in placed] == ["/manual"]
    assert isinstance(app.router.routes[-1], StarletteMount)
    assert attach_mounts(app, []) == []


# --- conditional mounts ------------------------------------------------------------------------


def test_static_site_serves_index_html_and_files(tmp_path: Path, db_conn):
    site = tmp_path / "site"
    (site / "guide").mkdir(parents=True)
    (site / "index.html").write_text("<h1>docs home</h1>")
    (site / "guide" / "index.html").write_text("<h1>guide</h1>")
    (site / "style.css").write_text("body{}")

    app = rb2.create_app().add_channel(WebChannel().set_frontend(_spa(tmp_path))).mount_static("/mkdocs", site)
    server = app.fastapi(db=db_conn, extensions={"web": app.channel("web").extension()})
    with TestClient(server) as client:
        assert client.get("/mkdocs/").text == "<h1>docs home</h1>"
        assert client.get("/mkdocs/guide/").text == "<h1>guide</h1>"
        assert client.get("/mkdocs/style.css").text == "body{}"
        assert client.get("/mkdocs", follow_redirects=False).status_code == 307
        assert "spa" in client.get("/elsewhere").text


def test_a_required_static_site_that_is_missing_fails_the_boot_naming_it(tmp_path: Path, db_conn):
    app = rb2.create_app().mount_static("/mkdocs", tmp_path / "site")
    assert len(app.mounts()) == 1  # declaration is fine; resolution is at build
    with pytest.raises(RuntimeError, match=r"static site 'mkdocs' at /mkdocs: directory .*site does not exist"):
        app.fastapi(db=db_conn, extensions={"web": WebChannel().extension()})


def test_an_optional_static_site_that_is_missing_is_skipped_with_a_warning(tmp_path: Path, db_conn, caplog):
    app = (
        rb2.create_app()
        .add_channel(WebChannel().set_frontend(_spa(tmp_path)))
        .mount_static("/mkdocs", tmp_path / "site", required=False)
    )
    with caplog.at_level("WARNING", logger="serve"):
        server = app.fastapi(db=db_conn, extensions={"web": app.channel("web").extension()})
    assert "static site 'mkdocs' at /mkdocs" in caplog.text and "not mounted" in caplog.text
    assert [r.path for r in server.router.routes if isinstance(r, StarletteMount)] == [""]
    with TestClient(server) as client:
        assert "spa" in client.get("/mkdocs/").text  # the path stays the SPA's


def test_a_mount_declared_conditionally_is_simply_absent(db_conn):
    enabled = False
    app = rb2.create_app()
    if enabled:
        app.mount("/mcp", _sub_app("mcp"))
    server = app.fastapi(db=db_conn, extensions={"web": WebChannel().extension()})
    assert not any(isinstance(r, StarletteMount) for r in server.router.routes)
    with TestClient(server) as client:
        assert client.get("/mcp/").status_code == 404


# --- lifespan chaining -------------------------------------------------------------------------


async def test_mount_lifespans_run_inside_ragbitss_after_extensions_and_unwind_in_reverse(db_conn):
    events: list[str] = []

    @asynccontextmanager
    async def extension_lifespan(app):
        events.append("ext:enter")
        yield
        events.append("ext:exit")

    app = rb2.create_app().mount("/mcp", _sub_app("mcp", events)).mount("/voice", _sub_app("voice", events))
    server = app.fastapi(db=db_conn, extensions={"ext": Extension(id="ext", lifespan=extension_lifespan)})
    async with server.router.lifespan_context(server):
        assert events == ["ext:enter", "mcp:enter", "voice:enter"]
        assert server.state.db is db_conn  # a mount's startup runs with the database already open
    assert events == ["ext:enter", "mcp:enter", "voice:enter", "voice:exit", "mcp:exit", "ext:exit"]


async def test_a_mount_that_fails_to_start_unwinds_what_started_before_it(db_conn):
    events: list[str] = []

    @asynccontextmanager
    async def broken(app):
        events.append("broken:enter")
        raise RuntimeError("session manager refused")
        yield  # pragma: no cover

    app = rb2.create_app().mount("/ok", _sub_app("ok", events)).mount("/broken", _sub_app("x"), lifespan=broken)
    server = app.fastapi(db=db_conn, extensions={})
    with pytest.raises(RuntimeError, match="session manager refused"):
        async with server.router.lifespan_context(server):
            pass  # pragma: no cover
    assert events == ["ok:enter", "broken:enter", "ok:exit"]
    assert server.state.db is None  # the database was released too


async def test_lifespan_false_mounts_without_entering_and_a_custom_factory_replaces_the_derived_one(db_conn):
    events: list[str] = []

    @asynccontextmanager
    async def custom(sub):
        events.append(f"custom:{type(sub).__name__}")
        yield
        events.append("custom:exit")

    app = rb2.create_app().mount("/quiet", _sub_app("quiet", events), lifespan=False)
    app.mount("/custom", _sub_app("ignored", events), lifespan=custom)
    server = app.fastapi(db=db_conn, extensions={})
    async with server.router.lifespan_context(server):
        assert events == ["custom:Starlette"]
    assert events == ["custom:Starlette", "custom:exit"]


def test_a_mounted_apps_startup_is_visible_to_its_requests(db_conn):
    """The whole point of chaining: a sub-app whose handlers need state its lifespan creates."""

    @asynccontextmanager
    async def lifespan(app):
        app.state.ready = "yes"
        yield

    async def ready(request):
        return PlainTextResponse(getattr(request.app.state, "ready", "no"))

    sub = Starlette(routes=[Route("/", ready)], lifespan=lifespan)
    server = rb2.create_app().mount("/svc", sub).fastapi(db=db_conn, extensions={})
    with TestClient(server) as client:
        assert client.get("/svc/").text == "yes"
