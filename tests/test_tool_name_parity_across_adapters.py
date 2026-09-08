"""One tool, one name, whatever ran it — the capability seam's promise at the wire.

Core qualifies every tool once, as ``{qualifier}__{method_name}``, so that an adapter *cannot*
forget to namespace and every SDK shows the model the same string
(:class:`rb2.core.tools.ToolDescriptor`). The point of doing it in core is that a consumer keyed
on a tool name — the frontend's plan-tool fold, analytics, a channel's allowlist — works for every
adapter or none.

Claude is the one edge that carries tools over a transport of its own, an in-process MCP server,
and the SDK reports calls under ``mcp__{server}__{tool}``. That prefix used to reach the wire, so a
tool named ``update_plan`` arrived as ``update_plan`` on Pydantic and OpenAI and as
``mcp__capabilities__update_plan`` on Claude: the fold matched two adapters out of three, silently,
and no test noticed because each adapter was only ever checked against itself.

These tests check them against *each other*, which is the only way that class of defect shows up.
"""

from __future__ import annotations

from ag_ui.core.events import EventType
from claude_agent_sdk import AssistantMessage
from claude_agent_sdk.types import ToolUseBlock
from rb2.adapters.claude.connected_tools import TOOL_PREFIX, wire_name
from rb2.adapters.claude.mapper import ClaudeAguiMapper
from rb2.core.capability import Capability, reset_turn_capabilities, set_turn_capabilities
from rb2.core.tools import ToolSpec

#: The qualified name core would mint for `update_plan` on a producer keyed `planner`.
QUALIFIED = "planner__update_plan"


async def _noop(steps: str = "") -> str:
    """A real signature, not ``**kwargs``: OpenAI and Pydantic infer the tool schema from it."""
    return f"ok {steps}".strip()


def _spec(name: str = QUALIFIED) -> ToolSpec:
    return ToolSpec(
        name=name,
        method_name=name.rsplit("__", 1)[-1],
        description="Lay out the steps.",
        parameters={"type": "object", "properties": {}},
        handler=_noop,
        raw_handler=_noop,
    )


def _tool_call_names(events: list) -> list[str]:
    return [e.tool_call_name for e in events if e.type == EventType.TOOL_CALL_START]


# --- the Claude edge ------------------------------------------------------------------------------


def test_wire_name_strips_our_own_mcp_prefix():
    assert wire_name(f"{TOOL_PREFIX}{QUALIFIED}") == QUALIFIED


def test_wire_name_leaves_claudes_built_in_tools_alone():
    """Built-ins carry no prefix; stripping by pattern rather than by our constant would maul them."""
    for built_in in ["WebSearch", "Bash", "Read"]:
        assert wire_name(built_in) == built_in


def test_wire_name_leaves_a_third_party_mcp_server_alone():
    """A name from someone else's MCP server is genuinely that server's — flattening it could
    collide with ours, and we have no standing to rename it."""
    assert wire_name("mcp__github__create_issue") == "mcp__github__create_issue"


def test_the_assistant_message_path_emits_the_unprefixed_name():
    mapper = ClaudeAguiMapper()
    block = ToolUseBlock(id="t-1", name=f"{TOOL_PREFIX}{QUALIFIED}", input={"steps": []})
    events = list(mapper.map(AssistantMessage(content=[block], model="claude-haiku-4-5")))

    assert _tool_call_names(events) == [QUALIFIED]


def test_the_streaming_path_emits_the_unprefixed_name():
    """The partial-message path is a separate branch from the assistant-message one, and a fix
    applied to only one of them shows up as "works until you turn on streaming"."""
    mapper = ClaudeAguiMapper()
    mapper._message_id = "m-1"
    # `_map_stream_event` takes the raw Anthropic event dict — what `map()` hands it off a
    # StreamEvent — so the branch is exercised without constructing the SDK envelope.
    events = mapper._map_stream_event(
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "tool_use", "id": "t-2", "name": f"{TOOL_PREFIX}{QUALIFIED}"},
        }
    )

    assert _tool_call_names(events) == [QUALIFIED]


# --- the parity the seam promises -----------------------------------------------------------------


def test_every_adapter_shows_the_model_the_same_tool_name():
    """One ToolSpec through all three renderers: the model — and therefore the wire — sees one name.

    Pydantic and OpenAI register under ``spec.name`` directly, so this asserts what Claude does
    against what they do, rather than against a string this test chose.
    """
    from rb2.adapters.claude.connected_tools import build_tools as claude_tools
    from rb2.adapters.openai.connected_tools import build_tools as openai_tools
    from rb2.adapters.pydantic.connected_tools import build_tools as pydantic_tools

    spec = _spec()
    # All three read the turn's set ambiently (`current_capabilities()`), which is itself part of
    # the seam: an app hands tools to the runtime, never to an adapter.
    token = set_turn_capabilities(Capability(tools=[spec]))
    try:
        pydantic_names = {t.name for ts in pydantic_tools() for t in ts.tools.values()}
        openai_names = {t.name for t in openai_tools()}
        _server, claude_allowed = claude_tools()
    finally:
        reset_turn_capabilities(token)
    claude_names = {wire_name(name) for name in claude_allowed}

    assert pydantic_names == openai_names == claude_names == {spec.name}
