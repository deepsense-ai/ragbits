"""Lifting a v1 application's own routes off its ``RagbitsAPI`` (@nb/task/0075).

These drive a **real** ``RagbitsAPI`` subclass — so v1's own server routes, its lifespan and its UI
mount are all genuinely present — and assert that what comes back is the application's surface and
nothing of v1's server.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator

import pytest
from fastapi import Depends, FastAPI
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from ragbits.chat.api import RagbitsAPI
from ragbits.chat.interface import ChatInterface
from ragbits.chat.interface.types import ChatContext
from rb2.adapters.ragbits.routes import V1_SERVER_ROUTES, v1_routes


class Desk(ChatInterface):
    async def chat(self, message: str, history, context: ChatContext) -> AsyncGenerator:
        yield self.create_text_response("hi")


async def _who() -> str:
    """Stands in for an app's own identity dependency (e.g. a `UserEmail` provider)."""
    return "someone@example.com"


class AppWithRoutes(RagbitsAPI):
    """A v1 app that registers its own endpoints, the way a real one does."""

    def setup_routes(self) -> None:
        super().setup_routes()

        @self.app.get("/api/saved-questions")
        async def saved_questions() -> list[dict]:
            return [{"id": "q1"}]

        @self.app.post("/api/scheduled-tasks", status_code=201)
        async def create_task() -> dict:
            return {"id": "t1"}

        @self.app.get("/api/user/me")
        async def me(who: str = Depends(_who)) -> dict:
            return {"email": who}

        # collides with ragbits — kept here so the exclude/prefix escape hatches can be exercised
        @self.app.get("/api/conversations")
        async def conversations() -> list:
            return []

        self.app.mount("/docs-site", StaticFiles(directory=".", html=False), name="docs-site")


@pytest.fixture
def api() -> AppWithRoutes:
    return AppWithRoutes(chat_interface=Desk)


def _paths(router) -> set[str]:
    return {r.path for r in router.routes if isinstance(r, APIRoute)}


def test_the_applications_own_routes_are_carried(api):
    paths = _paths(v1_routes(api))

    assert {"/api/saved-questions", "/api/scheduled-tasks", "/api/user/me"} <= paths


def test_v1s_own_server_routes_are_left_behind(api):
    """ragbits serves every one of these itself — a second copy would shadow or be shadowed."""
    paths = _paths(v1_routes(api))

    assert paths.isdisjoint(V1_SERVER_ROUTES)
    for reserved in ("/api/chat", "/api/config", "/api/feedback", "/api/upload", "/api/user", "/api/theme"):
        assert reserved not in paths


def test_the_catch_all_never_comes_across(api):
    """`/{full_path:path}` is v1's SPA fallback; harvested onto ragbits it would swallow the UI."""
    assert "/{full_path:path}" not in _paths(v1_routes(api))


def test_a_route_keeps_its_own_dependencies(api):
    """Identity is not translated: the route still resolves whoever it was written to resolve."""
    router = v1_routes(api)
    app = FastAPI()
    app.include_router(router)

    with TestClient(app) as client:
        assert client.get("/api/user/me").json() == {"email": "someone@example.com"}


def test_a_carried_route_still_serves(api):
    router = v1_routes(api)
    app = FastAPI()
    app.include_router(router)

    with TestClient(app) as client:
        assert client.get("/api/saved-questions").json() == [{"id": "q1"}]
        assert client.post("/api/scheduled-tasks").status_code == 201


def test_a_static_mount_is_skipped_not_crashed_on(api, caplog):
    """A Mount cannot ride an APIRouter. Skipping is right; skipping *silently* is not."""
    with caplog.at_level("INFO", logger="serve"):
        router = v1_routes(api)

    assert "/docs-site" not in _paths(router)
    assert "docs-site" in caplog.text


def test_exclude_drops_an_app_route_that_would_collide(api):
    """The escape hatch for an app that would rather drop its colliding route than prefix it."""
    assert "/api/conversations" in _paths(v1_routes(api))
    assert "/api/conversations" not in _paths(v1_routes(api, exclude={"/api/conversations"}))
