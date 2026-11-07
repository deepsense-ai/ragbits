"""[ADR 0103] The per-turn half of the evaluation API: the hook that publishes a turn's scopes, the
tool filter, and the capability wrapper — and that the wrapper fails closed when the hook did not
run.
"""

from __future__ import annotations

import logging
from typing import Any

from rb2.core.capability import Capability
from rb2.core.principal import Principal
from rb2.core.tools import ToolSpec
from rb2.permissions import (
    ADMIN_SCOPE,
    EXTENSION_ID,
    Declarations,
    PermissionStore,
    ScopedCapability,
    permitted_tools,
    scopes_of,
)
from rb2.permissions import extension as permissions_extension


async def _noop(**_: Any) -> str:
    return "ok"


def _spec(name: str) -> ToolSpec:
    return ToolSpec(name=name, method_name=name, description=name, parameters={"type": "object"}, handler=_noop)


class _Ctx:
    def __init__(self, principal: Principal | None) -> None:
        self.principal = principal
        self.extras: dict[str, Any] = {}
        self.agent_name = "travel"


def _names(tools: list[ToolSpec]) -> list[str]:
    return [t.name for t in tools]


# --- permitted_tools ---------------------------------------------------------------------------------


def test_exact_prefix_and_ungated_tools():
    tools = [_spec("hubspot__search"), _spec("hubspot__write"), _spec("weather__today")]
    rules = {"hubspot__*": "tools:hubspot", "hubspot__write": "tools:hubspot-write"}

    assert _names(permitted_tools({"tools:hubspot"}, tools, rules)) == ["hubspot__search", "weather__today"]
    assert _names(permitted_tools({"tools:hubspot", "tools:hubspot-write"}, tools, rules)) == _names(tools)
    assert _names(permitted_tools(set(), tools, rules)) == ["weather__today"]


def test_a_default_scope_gates_the_tools_no_rule_names():
    """The reference application's MCP policy denied unknown tools; ``default_scope`` reproduces it."""
    tools = [_spec("hubspot__search"), _spec("weather__today")]
    kept = permitted_tools({"tools:any"}, tools, {"hubspot__*": "tools:hubspot"}, default_scope="tools:any")
    assert _names(kept) == ["weather__today"]
    assert permitted_tools(set(), tools, {}, default_scope="tools:any") == []


def test_no_scopes_at_all_withholds_every_gated_tool():
    tools = [_spec("hubspot__search"), _spec("weather__today")]
    assert _names(permitted_tools(None, tools, {"hubspot__*": "tools:hubspot"})) == ["weather__today"]


# --- the hook and the slot ----------------------------------------------------------------------------


async def test_the_hook_publishes_the_turns_scopes(db, tenant):
    ext = permissions_extension()
    app_stub = type("AppStub", (), {})()
    import rb2.permissions

    rb2.permissions.register(app_stub, scopes=["a:x", "b:y"], roles={"r": ["a:x"]})
    ext.configure(app_stub)
    await PermissionStore(db, ext.hooks.declared).aset_user_scopes(tenant, "alice", grants=["b:y"], denies=[])

    ctx = _Ctx(Principal(user_id="alice", tenant_key=tenant, roles=["r"]))
    await ext.hooks.before_turn(ctx, db)

    assert ctx.extras[EXTENSION_ID] == {"scopes": ["a:x", "b:y"], "roles": ["r"]}
    assert scopes_of(ctx) == {"a:x", "b:y"}


async def test_the_hook_does_nothing_without_a_principal(db):
    ctx = _Ctx(None)
    await permissions_extension().hooks.before_turn(ctx, db)
    assert ctx.extras == {}
    assert scopes_of(ctx) is None


async def test_the_hook_never_raises(db, tenant, caplog):
    class _Broken:
        async def aread(self, fn):
            raise RuntimeError("boom")

    ctx = _Ctx(Principal(user_id="alice", tenant_key=tenant))
    with caplog.at_level(logging.ERROR, logger="serve"):
        await permissions_extension().hooks.before_turn(ctx, _Broken())
    assert scopes_of(ctx) is None
    assert "could not read the caller's scopes" in caplog.text


def test_the_extension_declares_the_admin_scope_without_register():
    ext = permissions_extension()
    assert ext.hooks.declared.scopes.keys() == {ADMIN_SCOPE}
    assert ext.config() == {"enabled": True, "admin_scope": ADMIN_SCOPE, "workspace_entry": True}
    assert ext.on_tenant_erase is not None


def test_the_admin_console_entry_can_be_turned_off():
    assert permissions_extension(workspace_entry=False).config()["workspace_entry"] is False


# --- ScopedCapability ---------------------------------------------------------------------------------


class _Provider:
    async def for_turn(self, ctx, db) -> Capability:
        return Capability(tools=[_spec("hubspot__search"), _spec("weather__today")], context=[])


async def test_scoped_capability_filters_by_the_published_scopes(db):
    wrapped = ScopedCapability(_Provider(), {"hubspot__*": "tools:hubspot"})
    ctx = _Ctx(Principal(user_id="alice", tenant_key="t"))

    ctx.extras[EXTENSION_ID] = {"scopes": ["tools:hubspot"], "roles": []}
    assert _names((await wrapped.for_turn(ctx, db)).tools) == ["hubspot__search", "weather__today"]

    ctx.extras[EXTENSION_ID] = {"scopes": [], "roles": []}
    assert _names((await wrapped.for_turn(ctx, db)).tools) == ["weather__today"]


async def test_scoped_capability_fails_closed_and_warns_once_when_the_hook_did_not_run(db, caplog):
    wrapped = ScopedCapability(_Provider(), {"hubspot__*": "tools:hubspot"})
    ctx = _Ctx(Principal(user_id="alice", tenant_key="t"))
    with caplog.at_level(logging.WARNING, logger="serve"):
        first = await wrapped.for_turn(ctx, db)
        second = await wrapped.for_turn(ctx, db)
    assert _names(first.tools) == _names(second.tools) == ["weather__today"]
    assert caplog.text.count("is the 'permissions' extension in this agent's roster") == 1


def test_declarations_are_what_register_normalises():
    declared = Declarations.build(scopes=[("a:x", "A")], roles={"r": ["a:x"]})
    assert declared.scopes["a:x"].description == "A"
    assert declared.role_scopes["r"] == {"a:x"}
