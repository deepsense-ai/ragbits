"""Desktop tool ownership, cancellation, capability limits and authenticated route results."""

import asyncio

import httpx
import pytest
from fastapi import FastAPI
from rb2.desktop import DesktopChannel
from rb2.desktop.local_tools import close_session, create_session, get_session, request_local_tool
from rb2.desktop.routes import build_router
from rb2.ext import Principal
from rb2.ext.http import get_principal


@pytest.mark.asyncio
async def test_device_sessions_are_isolated_and_cancel_pending_work():
    owner = ("tenant", "alice")
    session_id = create_session(owner, ["screenshot"])
    session = get_session(session_id, owner)
    assert get_session(session_id, ("other-tenant", "alice")) is None
    assert get_session(session_id, ("tenant", "bob")) is None
    with pytest.raises(RuntimeError, match="not enabled"):
        await session.request("run_command", {})
    task = asyncio.create_task(session.request("screenshot", {}))
    request = await session.queue.get()
    assert request["name"] == "screenshot"
    close_session(session_id)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert get_session(session_id, owner) is None


@pytest.mark.asyncio
async def test_a_tool_without_an_attached_desktop_is_refused():
    with pytest.raises(RuntimeError, match="attached desktop"):
        await request_local_tool("screenshot", {})


@pytest.mark.asyncio
async def test_only_the_owner_can_read_and_complete_a_device_request():
    app = FastAPI()
    app.include_router(build_router(DesktopChannel(), object()))
    alice = Principal(user_id="alice", tenant_key="one")
    bob = Principal(user_id="bob", tenant_key="one")
    principal = alice
    app.dependency_overrides[get_principal] = lambda: principal
    session_id = create_session(("one", "alice"), ["run_command"])
    session = get_session(session_id, ("one", "alice"))
    task = asyncio.create_task(session.request("run_command", {"command": "printf hello"}))
    await asyncio.sleep(0)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        principal = bob
        route = f"/api/desktop/sessions/{session_id}"
        assert (await client.get(f"{route}/request")).status_code == 404
        principal = alice
        request = (await client.get(f"{route}/request")).json()
        principal = bob
        result_route = f"{route}/results/{request['id']}"
        assert (await client.post(result_route, json={"result": {"stdout": "forged"}})).status_code == 404
        principal = alice
        assert (
            await client.post(result_route, json={"result": {"stdout": "hello", "exit_code": 0}})
        ).status_code == 200
        assert await task == {"stdout": "hello", "exit_code": 0}
        assert (await client.post(result_route, json={"result": {}})).status_code == 404
    close_session(session_id)


@pytest.mark.asyncio
async def test_attached_device_roundtrip_and_stop_cancel_the_served_turn(db_conn, monkeypatch, tenant):
    import json
    import socket

    import uvicorn
    from ag_ui.core import RunFinishedEvent, RunStartedEvent
    from rb2.desktop import desktop
    from rb2.serve.app import build_fastapi_app

    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("BASE_URL", "http://localhost:8000")
    completed = []
    cancelled = asyncio.Event()

    class Agent:
        sdk = "device-test"

        def stream(self, ctx):
            return self.generate(ctx)

        async def generate(self, ctx):
            yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
            try:
                completed.append(await request_local_tool("run_command", {"command": "printf hello"}))
                await request_local_tool("run_command", {"command": "never execute"})
            finally:
                cancelled.set()
            yield RunFinishedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)

    app = build_fastapi_app(
        adapters={"device-test": Agent()}, db=db_conn, extensions={"desktop": desktop(agent="device-test")}
    )
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="on"))
    serve = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        for _ in range(300):
            if server.started:
                break
            if serve.done():
                serve.result()
            await asyncio.sleep(0.01)
        assert server.started
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{sock.getsockname()[1]}", timeout=10) as client:
            body = {
                "threadId": "device-roundtrip",
                "runId": "one",
                "messages": [{"id": "user", "role": "user", "content": "check desktop"}],
                "state": None,
                "tools": [],
                "context": [],
                "forwardedProps": {"desktop_capabilities": ["run_command"], "desktop_session": "forged"},
            }
            async with client.stream("POST", "/api/desktop/agui", json=body) as response:
                assert response.status_code == 200
                lines = response.aiter_lines()
                event = json.loads((await anext(lines)).removeprefix("data: "))
                session_id = event["value"]["id"]
                assert session_id != "forged"
                route = f"/api/desktop/sessions/{session_id}"
                request = (await client.get(f"{route}/request")).json()
                assert request["arguments"] == {"command": "printf hello"}
                result = await client.post(f"{route}/results/{request['id']}", json={"result": {"stdout": "hello"}})
                assert result.status_code == 200
                request = (await client.get(f"{route}/request")).json()
                assert request["arguments"] == {"command": "never execute"}
                assert (await client.post(f"{route}/cancel")).status_code == 200
                await asyncio.wait_for(cancelled.wait(), 3)
            assert completed == [{"stdout": "hello"}]
            assert (await client.get(f"{route}/request")).status_code == 404
    finally:
        server.should_exit = True
        await asyncio.wait_for(serve, 5)


@pytest.mark.asyncio
async def test_inline_blob_route_preserves_principal_and_core_access_checks():
    from fastapi import FastAPI

    owner = Principal(user_id="alice", tenant_key="one")
    principal = owner
    blob_id = "a" * 64
    calls = []

    class Runtime:
        async def read_blob(self, caller, requested):
            calls.append((caller, requested))
            if caller == owner and requested == blob_id:
                return b"image data", "image/png"
            return None

    app = FastAPI()
    app.include_router(build_router(DesktopChannel(), Runtime()))
    app.dependency_overrides[get_principal] = lambda: principal
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/api/desktop/blobs/{blob_id}")
        assert response.status_code == 200 and response.content == b"image data"
        assert response.headers["content-disposition"] == "attachment"
        assert response.headers["x-content-type-options"] == "nosniff"
        principal = Principal(user_id="alice", tenant_key="other")
        assert (await client.get(f"/api/desktop/blobs/{blob_id}")).status_code == 404
        principal = Principal(user_id="bob", tenant_key="one")
        assert (await client.get(f"/api/desktop/blobs/{blob_id}")).status_code == 404
        before = len(calls)
        assert (await client.get("/api/desktop/blobs/not-a-blob")).status_code == 404
        assert len(calls) == before
