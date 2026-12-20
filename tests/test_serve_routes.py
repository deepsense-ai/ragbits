"""The route inventory both build-time guards read (``rb2.serve.routes``), and the two policies
over it: an exact method+path collision refuses a router or channel, a namespace claim refuses a
mount. Build-level cases go through ``build_fastapi_app`` so the ordering of the build steps is
under test too, not only the helpers."""

from __future__ import annotations

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from rb2.core.channel import Channel
from rb2.core.extension import Extension, Server
from rb2.serve.app import build_fastapi_app
from rb2.serve.mounts import Mount, attach_mounts
from rb2.serve.routes import api_endpoints, http_routes, mount_claims, route_key
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Mount as StarletteMount
from starlette.routing import Route


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    monkeypatch.delenv("RAGBITS_DISABLE_EXTENSIONS", raising=False)
    monkeypatch.setenv("BASE_URL", "http://localhost:8000")
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", "")
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")


def _nested() -> APIRouter:
    """``/outer`` (include prefix) → ``/mid`` (router prefix) → ``/inner`` (include prefix)."""
    leaf = APIRouter(prefix="/leaf")

    @leaf.get("/items/{item_id:int}")
    async def item(item_id: int) -> dict:
        return {"id": item_id}

    @leaf.post("/items/{item_id:int}")
    async def update(item_id: int) -> dict:
        return {"id": item_id}

    middle = APIRouter(prefix="/mid")
    middle.include_router(leaf, prefix="/inner")
    return middle


def _ok(request):
    return PlainTextResponse("ok")


# --- the inventory -----------------------------------------------------------------------------


def test_the_inventory_descends_every_level_of_inclusion_in_registration_order():
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @app.get("/first")
    async def first() -> dict:
        return {}

    app.include_router(_nested(), prefix="/outer")
    app.router.routes.append(Route("/plain", _ok))
    app.router.routes.append(StarletteMount("", app=Starlette()))

    routes = list(http_routes(app.routes))
    assert [route.path for route in routes] == [
        "/first",
        "/outer/mid/inner/leaf/items/{item_id:int}",
        "/outer/mid/inner/leaf/items/{item_id:int}",
        "/plain",
    ]
    # The sub-application mount (the SPA catch-all shape) is not an HTTP route of this server.
    assert [route.api for route in routes] == [True, True, True, False]
    # Only FastAPI routes feed the collision guard.
    assert ("/plain", "GET") not in set(api_endpoints(app.routes))
    assert ("/outer/mid/inner/leaf/items/{item_id:int}", "POST") in set(api_endpoints(app.routes))


def test_the_collision_key_erases_parameter_names_and_converters_but_keeps_the_method():
    assert route_key("/r/{id}", "get") == route_key("/r/{report_id}", "GET")
    assert route_key("/r/{id:int}", "GET") == route_key("/r/{id}", "GET")
    assert route_key("/r/{id}", "GET") != route_key("/r/{id}", "POST")
    assert route_key("/r/{id}", "GET") != route_key("/r/{id}/x", "GET")


@pytest.mark.parametrize(
    ("route_path", "claimed"),
    [
        ("/tools", True),
        ("/tools/", True),
        ("/tools/{name}", True),
        ("/tools/{rest:path}", True),
        ("/tools-extra", False),  # a shared string prefix is not a shared namespace
        ("/toolsx/{name}", False),
        ("/{section}", False),  # a parameter stands for one concrete segment, not for the mount
        ("/api/tools", False),
    ],
)
def test_a_mount_claims_its_own_path_and_everything_beneath_it(route_path, claimed):
    assert mount_claims("/tools", route_path) is claimed


# --- the collision policy: exact method + path -------------------------------------------------


def test_the_same_path_on_distinct_methods_is_not_a_collision(db_conn):
    first, second = APIRouter(), APIRouter()

    @first.get("/api/reports/{id}")
    async def read(id: str) -> dict:
        return {"read": id}

    @second.delete("/api/reports/{report_id}")
    async def delete(report_id: str) -> dict:
        return {"deleted": report_id}

    app = build_fastapi_app(adapters={}, db=db_conn, extensions={}, extra_routers=[(first, ""), (second, "")])
    with TestClient(app) as client:
        assert client.get("/api/reports/a").json() == {"read": "a"}
        assert client.delete("/api/reports/a").json() == {"deleted": "a"}


def test_a_collision_deep_inside_nested_routers_is_refused_naming_the_full_path(db_conn):
    flat = APIRouter()

    @flat.get("/outer/mid/inner/leaf/items/{other}")
    async def shadowed(other: str) -> dict:
        return {}

    with pytest.raises(ValueError, match="collide with each other") as exc:
        build_fastapi_app(adapters={}, db=db_conn, extensions={}, extra_routers=[(_nested(), "/outer"), (flat, "")])
    assert "GET /outer/mid/inner/leaf/items/{other}" in str(exc.value)
    assert "POST" not in str(exc.value)


def test_extension_routes_cannot_shadow_core_even_without_a_channel():
    router = APIRouter()

    @router.get("/health")
    async def duplicate() -> dict:
        return {}

    with pytest.raises(ValueError, match="GET /health"):
        build_fastapi_app(extensions={"probe": Extension("probe", server=Server(routers=(router,)))})


def test_settings_put_accepts_preflight_only_from_an_allowed_origin():
    from rb2.settings import settings

    origin = "https://app.example"
    server = build_fastapi_app(extensions={"settings": settings(form={"type": "object"})}, cors_origins=[origin])
    assert "put" in server.openapi()["paths"]["/api/settings"]
    headers = {"Access-Control-Request-Method": "PUT", "Access-Control-Request-Headers": "content-type"}
    client = TestClient(server)
    allowed = client.options("/api/settings", headers={**headers, "Origin": origin})
    assert allowed.status_code == 200 and allowed.headers["access-control-allow-origin"] == origin
    refused = client.options("/api/settings", headers={**headers, "Origin": "https://other.example"})
    assert refused.status_code == 400


def test_a_channel_route_that_duplicates_an_application_route_is_refused(db_conn):
    router = APIRouter()

    @router.post("/hooks/{source}")
    async def app_hook(source: str) -> dict:
        return {}

    def mount(runtime, app):
        @app.post("/hooks/{name}")
        async def channel_hook(name: str) -> dict:
            return {}

    extensions = {"hooks": Extension(id="hooks", channel=Channel(mount=mount))}
    with pytest.raises(ValueError, match=r"channel 'hooks' registers routes this server already serves") as exc:
        build_fastapi_app(adapters={}, db=db_conn, extensions=extensions, extra_routers=[(router, "")])
    assert "POST /hooks/{}" in str(exc.value)


# --- the shadowing policy: a namespace, whatever the method ------------------------------------


def test_a_mount_over_a_nested_router_namespace_is_refused_whatever_the_method(db_conn):
    with pytest.raises(ValueError, match=r"/outer/mid  \(route /outer/mid/inner/leaf/items/\{item_id:int\}\)"):
        build_fastapi_app(
            adapters={},
            db=db_conn,
            extensions={},
            extra_routers=[(_nested(), "/outer")],
            mounts=[Mount("/outer/mid", Starlette(), "shadow")],
        )


def test_a_plain_starlette_route_a_channel_adds_is_a_served_namespace(db_conn):
    """The collision guard reads FastAPI routes only; the shadowing guard reads every HTTP route."""

    def mount(runtime, app):
        app.router.routes.append(Route("/status/live", _ok))

    extensions = {"status": Extension(id="status", channel=Channel(mount=mount))}
    with pytest.raises(ValueError, match=r"/status  \(route /status/live\)"):
        build_fastapi_app(adapters={}, db=db_conn, extensions=extensions, mounts=[Mount("/status", Starlette(), "s")])


def test_mounts_beside_similarly_spelled_routes_are_placed_before_the_catch_all():
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @app.get("/tools-extra")
    async def extra() -> dict:
        return {"route": "tools-extra"}

    app.router.routes.append(StarletteMount("", app=Starlette(routes=[Route("/{rest:path}", _ok)])))
    mounted = Starlette(routes=[Route("/", lambda request: PlainTextResponse("mounted"))])
    attach_mounts(app, [Mount("/tools", mounted, "tools")])

    kinds = [type(route).__name__ for route in app.router.routes[-3:]]
    assert kinds == ["Route", "Mount", "Mount"]  # redirect, the mount, then the catch-all
    assert app.router.routes[-1].path == ""
    with TestClient(app) as client:
        assert client.get("/tools-extra").json() == {"route": "tools-extra"}
        assert client.get("/tools/").text == "mounted"
        assert client.get("/elsewhere").text == "ok"
