"""The Claude MCP edge (`rb2.adapters.claude.connected_tools`): the per-tool `_run` wrapper.

No DB, no network — a ToolSpec with a hand-written handler is wrapped and its handler invoked
directly (SdkMcpTool.handler exposes the closure).
"""

from __future__ import annotations

from rb2.core.tools import ToolSpec, bind, describe_tools, guarded
from rb2.connections import ToolSpec


def _spec(handler) -> ToolSpec:
    return ToolSpec(
        name="cal__go",
        method_name="go",
        description="Go.",
        parameters={"type": "object", "properties": {}},
        handler=handler,
    )


async def test_tool_handler_error_surfaces_the_exception_type_not_its_text():
    """A failing tool comes back as an is_error result the model can react to — but the text must be
    the exception *type*, never the raw str(exc), which (e.g. from httpx) can embed an upstream URL."""

    async def boom(**kwargs):
        raise RuntimeError("connect failed to https://api.example/v1?token=SECRET")

    sdk_tool, _ = _as_sdk_tool(_spec(boom))
    result = await sdk_tool.handler({})

    assert result["is_error"] is True
    text = result["content"][0]["text"]
    assert text == "Tool cal__go failed: RuntimeError"
    assert "SECRET" not in text and "https://" not in text


async def test_tool_handler_success_wraps_the_return_in_a_text_block():
    async def ok(**kwargs):
        return {"answer": 42}

    sdk_tool, _ = _as_sdk_tool(_spec(ok))
    result = await sdk_tool.handler({})

    assert "is_error" not in result
    assert result["content"][0]["text"] == '{"answer": 42}'
