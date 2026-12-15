"""Runtime feature flags: ``behind_feature_flag`` in ``configure``, the host-table state
behind it, and the chokepoints that honour it — routes, turns, ``/api/config`` and the console."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import rb2
from ag_ui.core import BaseEvent, RunAgentInput, RunFinishedEvent, RunStartedEvent, UserMessage
from fastapi import APIRouter
from fastapi.testclient import TestClient
from rb2.core.adapter import NoMemory, NoMemoryReason, TurnContext
from rb2.core.capability import Capability
from rb2.core.channel import Channel
from rb2.core.extension import Extension, Policy, Server, Turn
from rb2.core.feature_flags import FeatureFlags
from rb2.core.hooks import TurnHooks
from rb2.core.principal import Principal
from rb2.core.runtime import AgentRuntime
from rb2.core.schemas import installed_schemas
from rb2.db import Database, apply_schemas
from rb2.web import WebChannel

FEATURES = "/api/console/features"


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch) -> None:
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


def probe_extension() -> Extension:
    router = APIRouter()

    @router.get("/api/probe")
    async def probe() -> dict:
        return {"ok": True}

    return Extension(id="probe", server=Server(routers=[router], config=lambda: {"mode": "full"}))


def serve(tmp_path: Path, *, default: bool) -> TestClient:
    probe = probe_extension()
    app = rb2.create_app().configure([rb2.behind_feature_flag(probe, default=default)])
    server = app.fastapi(
        db_factory=lambda: Database.open(tmp_path / "flags.redb"),
        extensions={"probe": probe, "web": WebChannel().extension()},
    )
    return TestClient(server)


@pytest.mark.parametrize("part", ["identity", "access", "scope_source", "channel"])
def test_flagging_a_security_slot_or_a_channel_fails(part: str) -> None:
    extension = (
        Extension(id="probe", channel=Channel())
        if part == "channel"
        else Extension(id="probe", policy=Policy(**{part: lambda: None}))
    )
    with pytest.raises(ValueError, match=part):
        rb2.create_app().configure([rb2.behind_feature_flag(extension)])


def test_a_flag_on_an_extension_the_server_does_not_run_fails_the_build(tmp_path: Path) -> None:
    app = rb2.create_app().configure([rb2.behind_feature_flag(probe_extension())])
    with pytest.raises(ValueError, match="behind a feature flag but is not enabled"):
        app.fastapi(db_factory=lambda: Database.open(tmp_path / "x.redb"), extensions={"web": WebChannel().extension()})


def test_in_debug_takes_a_flagged_side() -> None:
    entry = rb2.in_debug(probe_extension(), debug=rb2.behind_feature_flag(probe_extension(), default=False))
    assert rb2.create_app().configure([entry]).feature_flags() == {}
    assert rb2.create_app().configure([entry], debug=True).feature_flags() == {"probe": False}


def test_switching_off_hides_routes_and_publishes_only_off(tmp_path: Path, launcher) -> None:
    with serve(tmp_path, default=True) as client:
        assert client.get("/api/probe").status_code == 200
        assert client.get("/api/config").json()["features"]["probe"] == {"mode": "full"}

        switched = client.put(
            f"{FEATURES}/probe",
            json={"enabled": False, "updated_by": "ada@example.com"},
            headers=launcher.headers("features-manage"),
        )
        assert switched.json()["enabled"] is False

        assert client.get("/api/probe").status_code == 404
        assert client.get("/api/config").json()["features"]["probe"] == {"enabled": False}

        client.put(f"{FEATURES}/probe", json={"enabled": True}, headers=launcher.headers("features-manage"))
        assert client.get("/api/probe").status_code == 200


def test_a_default_off_flag_starts_off_and_lists_its_state(tmp_path: Path, launcher) -> None:
    with serve(tmp_path, default=False) as client:
        assert client.get("/api/probe").status_code == 404
        listed = client.get(FEATURES, headers=launcher.headers("features-read")).json()["features"]
        assert [(row["id"], row["enabled"], row["default"], row["updated_by"]) for row in listed] == [
            ("probe", False, False, None)
        ]


def test_the_console_routes_take_only_their_own_launcher_scope(tmp_path: Path, launcher) -> None:
    with serve(tmp_path, default=True) as client:
        assert client.get(FEATURES).status_code == 401
        assert client.get(FEATURES, headers=launcher.headers("admin")).status_code == 401
        switch = {"enabled": False}
        assert client.put(f"{FEATURES}/probe", json=switch).status_code == 401
        assert (
            client.put(f"{FEATURES}/probe", json=switch, headers=launcher.headers("features-read")).status_code == 401
        )
        assert client.get("/api/probe").status_code == 200


def test_switching_an_unflagged_extension_is_not_found(tmp_path: Path, launcher) -> None:
    with serve(tmp_path, default=True) as client:
        response = client.put(f"{FEATURES}/web", json={"enabled": False}, headers=launcher.headers("features-manage"))
        assert response.status_code == 404


class Recorder(TurnHooks):
    def __init__(self) -> None:
        self.phases: list[str] = []

    async def before_turn(self, ctx: TurnContext, db: Database) -> None:
        self.phases.append("before_turn")

    def in_commit(self, ctx: TurnContext, txn: object, turn_index: int) -> None:
        self.phases.append("in_commit")

    async def after_commit(self, ctx: TurnContext, turn_index: int, emit: object) -> None:
        self.phases.append("after_commit")


class Provider:
    def __init__(self) -> None:
        self.turns = 0

    async def for_turn(self, ctx: TurnContext, db: Database) -> Capability:
        self.turns += 1
        return Capability()


class Echo:
    sdk = "echo"

    async def stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        ctx.memory_outcome = NoMemory(NoMemoryReason.WITHHELD)
        yield RunStartedEvent(thread_id=ctx.conversation_id, run_id=ctx.run_input.run_id)
        yield RunFinishedEvent(thread_id=ctx.conversation_id, run_id=ctx.run_input.run_id)


def turn(thread: str) -> RunAgentInput:
    return RunAgentInput(
        thread_id=thread,
        run_id=f"run-{thread}",
        messages=[UserMessage(id=f"user-{thread}", content="hello")],
        state={},
        tools=[],
        context=[],
        forwarded_props={"agent": "echo"},
    )


async def test_a_switched_off_extension_sits_out_every_phase_of_a_turn(tmp_path: Path) -> None:
    hooks, provider = Recorder(), Provider()
    runtime = AgentRuntime(
        extensions={"probe": Extension(id="probe", turn=Turn(hooks=hooks, capability=provider))},
        feature_flags={"probe": False},
    )
    owner = Principal("owner", "tenant")
    async with runtime.lifespan(lambda: Database.open(tmp_path / "turns.redb"), {"echo": Echo()}):
        events = [event async for event in await runtime.run_turn(owner, turn("a"), channel="web")]
        assert any(isinstance(event, RunFinishedEvent) for event in events)
        assert hooks.phases == [] and provider.turns == 0

        await runtime.set_feature_enabled("probe", True, by="ada@example.com")
        _ = [event async for event in await runtime.run_turn(owner, turn("b"), channel="web")]
        assert hooks.phases == ["before_turn", "in_commit", "after_commit"]
        assert provider.turns == 1


async def test_another_writer_is_seen_once_the_snapshot_expires(tmp_path: Path) -> None:
    db = Database.open(tmp_path / "ttl.redb")
    apply_schemas(db, installed_schemas({}))
    now = [0.0]
    reader = FeatureFlags({"probe": True}, ttl_s=5.0, clock=lambda: now[0])
    writer = FeatureFlags({"probe": True})
    try:
        assert await reader.is_enabled(db, "probe") is True
        await writer.set(db, "probe", False, by=None)
        assert await reader.is_enabled(db, "probe") is True
        now[0] = 5.0
        assert await reader.is_enabled(db, "probe") is False
        assert await reader.is_enabled(db, "unflagged") is True
    finally:
        db.close()


def test_installed_interfaces_follow_the_flag_and_keep_console_private(tmp_path: Path, launcher) -> None:
    from rb2.ext import Console, WebSurface

    root = tmp_path / "dist/runtime"
    root.mkdir(parents=True)
    (root / "manifest.json").write_text('{"apiVersion":1}')
    (root / "index.js").write_text("export default {name:'probe'}")
    (root / "style.css").write_text(".probe{color:red}")
    (tmp_path / "index.html").write_text("<html></html>")
    (tmp_path / "ragbits-ui.json").write_text('{"runtimeApi":1,"plugins":[]}')
    probe = Extension(id="probe", surfaces={"web": WebSurface(tmp_path)}, console=Console(panel="<b>Private</b>"))
    web = WebChannel().set_frontend(tmp_path)
    app = rb2.create_app().configure([rb2.behind_feature_flag(probe, default=True)]).add_channel(web)
    server = app.fastapi(
        db_factory=lambda: Database.open(tmp_path / "ui.redb"),
        extensions={"probe": probe, "web": web.extension()},
    )
    with TestClient(server) as client:
        config = client.get("/api/config")
        assert "Private" not in config.text
        ui = config.json()["ui"]
        assert ui["plugins"] == ["probe"]
        entry = ui["modules"]["probe"]
        assert entry["apiVersion"] == 1 and entry["css"] is True
        base = f"/api/ui-modules/probe/{entry['digest']}"
        script = client.get(f"{base}/index.js")
        assert script.text == "export default {name:'probe'}"
        assert "immutable" in script.headers["cache-control"]
        assert client.get(f"{base}/style.css").text == ".probe{color:red}"
        for path in [f"{base}/manifest.json", "/api/ui-modules/probe/stale/index.js", f"{base}x/index.js"]:
            assert client.get(path).status_code == 404
        assert client.get(FEATURES).status_code in (401, 403)
        assert client.get(FEATURES, headers=launcher.headers("features-read")).json()["panels"] == {
            "probe": "<b>Private</b>"
        }
        client.put(f"{FEATURES}/probe", json={"enabled": False}, headers=launcher.headers("features-manage"))
        ui = client.get("/api/config").json()["ui"]
        assert ui["plugins"] == [] and not ui.get("modules")
        assert client.get(f"{base}/index.js").status_code == 404
        assert "panels" not in client.get(FEATURES, headers=launcher.headers("features-read")).json()
