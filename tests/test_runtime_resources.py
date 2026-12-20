from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest
import rb2
from ag_ui.core import RunAgentInput, RunStartedEvent, UserMessage
from rb2.core.channel import Channel
from rb2.core.extension import Extension
from rb2.core.principal import Principal
from rb2.core.runtime import AgentRuntime
from rb2.db import Database
from rb2.permissions import permissions, permissions_for
from rb2.serve.resources import resources_of, runtime_of


def _unstreamed(ctx):  # a structural adapter stub never asked for a turn
    raise AssertionError("not streamed")


async def test_headless_lifespan_binds_feature_services_and_closes_store(tmp_path: Path) -> None:
    extension = permissions(scopes=["reports:read"])
    runtime = AgentRuntime(extensions={extension.id: extension})
    path = tmp_path / "headless.redb"
    with pytest.raises(RuntimeError, match="not open"):
        permissions_for(runtime)
    async with runtime.lifespan(lambda: Database.open(path)) as resources:
        assert resources is runtime
        assert "reports:read" in permissions_for(resources).declared.scopes
        assert resources.identity is None
        with pytest.raises(RuntimeError, match="already open"):
            async with runtime.lifespan(lambda: Database.open(path)):
                pass
    with pytest.raises(RuntimeError, match="not open"):
        _ = runtime.db
    with pytest.raises(RuntimeError, match="not open"):
        _ = runtime.identity
    reopened = Database.open(path)
    reopened.close()


async def test_headless_channel_start_accepts_a_future_and_cancels_it_on_shutdown(tmp_path: Path) -> None:
    ready = asyncio.get_running_loop().create_future()
    runtime = AgentRuntime(
        extensions={"example": Extension(id="example", channel=Channel(start=lambda runtime: ready))}
    )
    async with runtime.lifespan(lambda: Database.open(tmp_path / "channel.redb")):
        assert not ready.done()
    assert ready.cancelled()


async def test_partial_channel_startup_unwinds_channels_and_database(tmp_path: Path) -> None:
    events = []

    async def worker(runtime):
        events.append("started")
        try:
            await asyncio.Event().wait()
        finally:
            assert runtime.is_open
            events.append("stopped")

    async def broken(runtime):
        raise ValueError("startup failure")

    runtime = AgentRuntime(
        extensions={
            "worker": Extension(id="worker", channel=Channel(start=worker)),
            "broken": Extension(id="broken", channel=Channel(start=broken)),
        }
    )
    path = tmp_path / "failure.redb"
    with pytest.raises(ValueError, match="startup failure"):
        async with runtime.lifespan(lambda: Database.open(path)):
            raise AssertionError("startup should fail before yielding")
    assert events == ["started", "stopped"]
    assert not runtime.is_open
    reopened = Database.open(path)
    reopened.close()


async def test_failed_schema_startup_releases_database(tmp_path: Path, monkeypatch) -> None:
    def broken(*args):
        raise ValueError("schema failure")

    monkeypatch.setattr("rb2.core.runtime.apply_schemas", broken)
    runtime = AgentRuntime()
    path = tmp_path / "schema.redb"
    with pytest.raises(ValueError, match="schema failure"):
        async with runtime.lifespan(lambda: Database.open(path)):
            pass
    assert not runtime.is_open
    reopened = Database.open(path)
    reopened.close()


async def test_http_resources_share_runtime_and_refuse_closed_access(tmp_path: Path) -> None:
    host = rb2.create_app().fastapi(extensions={}, db_factory=lambda: Database.open(tmp_path / "http.redb"))
    runtime = runtime_of(host)
    with pytest.raises(RuntimeError, match="outside"):
        resources_of(host)
    async with host.router.lifespan_context(host):
        assert resources_of(host) is runtime
        assert resources_of(host).db is host.state.db
    with pytest.raises(RuntimeError, match="outside"):
        resources_of(host)


def test_headless_startup_does_not_import_http_frameworks(tmp_path: Path) -> None:
    script = """
import asyncio
import importlib.abc
import sys
class BlockHTTP(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'fastapi', 'starlette'}:
            raise AssertionError('HTTP import: ' + fullname)
sys.meta_path.insert(0, BlockHTTP())
from rb2.core.runtime import AgentRuntime
from rb2.db import Database
async def main():
    runtime = AgentRuntime()
    async with runtime.lifespan(lambda: Database.open(sys.argv[1])) as resources:
        assert resources.is_open
    assert not runtime.is_open
asyncio.run(main())
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path / "isolated.redb")], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


async def test_headless_shutdown_drains_only_its_own_turns(tmp_path: Path) -> None:
    started = [asyncio.Event(), asyncio.Event()]

    class ParkedAdapter:
        sdk = "stub"

        def __init__(self, index):
            self.index = index

        async def stream(self, ctx):
            yield RunStartedEvent(thread_id=ctx.conversation_id, run_id=ctx.run_input.run_id)
            started[self.index].set()
            await asyncio.Event().wait()

    def payload(index):
        return RunAgentInput(
            thread_id=f"conversation-{index}",
            run_id=f"run-{index}",
            messages=[UserMessage(id="user", content="hello")],
            state={},
            tools=[],
            context=[],
            forwarded_props={"agent": "stub"},
        )

    first, second = AgentRuntime(), AgentRuntime()
    principal = Principal(user_id="alice", tenant_key="test")
    async with second.lifespan(lambda: Database.open(tmp_path / "second.redb"), {"stub": ParkedAdapter(1)}):
        second_handle = await second.run_turn(principal, payload(1), channel="test")
        await started[1].wait()
        async with first.lifespan(lambda: Database.open(tmp_path / "first.redb"), {"stub": ParkedAdapter(0)}):
            first_handle = await first.run_turn(principal, payload(0), channel="test")
            await started[0].wait()
        assert first_handle.done
        assert not second_handle.done
        assert second.is_open
    assert second_handle.done


def test_deferred_open_preserves_constructor_adapters_unless_overridden(db_conn):
    from types import SimpleNamespace

    adapter = SimpleNamespace(sdk="primary", stream=_unstreamed)
    runtime = AgentRuntime(adapters={"primary": adapter})
    with pytest.raises(ValueError, match="adapter.sdk"):
        runtime.open(db_conn, {"alias": adapter})
    assert not runtime.is_open
    runtime.open(db_conn)
    assert runtime.adapters == {"primary": adapter}
    runtime.close()
    runtime = AgentRuntime(adapters={"primary": adapter})
    runtime.open(db_conn, {})
    assert runtime.adapters == {}
    runtime.close()
