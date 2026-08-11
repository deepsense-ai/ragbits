"""The Claude MCP edge (`rb2.adapters.claude.connected_tools`): the per-tool `_run` wrapper.

No DB, no network — a ToolSpec with a hand-written handler is wrapped and its handler invoked
directly (SdkMcpTool.handler exposes the closure).
"""

from __future__ import annotations

from rb2.core.tools import ToolSpec, bind, describe_tools, guarded
from rb2.connections import ToolSpec
from rb2.connections.tools import _bind, _guarded, describe_tools


def _spec(handler) -> ToolSpec:
    return ToolSpec(
        name="cal__go",
        method_name="go",
        description="Go.",
        parameters={"type": "object", "properties": {}},
        # The edge reads `raw_handler`; `handler` is set to the same callable so a spec built here
        # still looks like one core built, and a test that reached for the wrong field would fail
        # loudly rather than silently exercising the guarded path.
        handler=handler,
        raw_handler=handler,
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


class _Tools:
    def __init__(self, credential: str) -> None:
        self._credential = credential

    async def go(self) -> str:
        """Go."""
        raise RuntimeError("connect failed to https://api.example/v1?token=SECRET")


async def test_a_spec_built_by_core_still_reaches_this_edges_error_shape():
    """The one the hand-written specs above cannot catch.

    Core binds each tool twice: `handler` is wrapped by `_guarded`, which answers a failure with a
    plain string so the SDKs that would otherwise tear the turn down get a tool result instead.
    Reading *that* here would mean this edge never sees an exception again — the `except` would be
    dead code, and Claude would get a sentence where it should get `is_error`, the flag its model
    actually reads. So this builds the spec the way core does, and asserts the flag survives.
    """
    described = describe_tools(_Tools, "cal")[0]
    sdk_tool, _ = _as_sdk_tool(_bind(described, _Tools("tok")))

    result = await sdk_tool.handler({})

    assert result["is_error"] is True
    assert result["content"][0]["text"] == "Tool cal__go failed: RuntimeError"


async def test_a_spec_without_a_raw_handler_falls_back_to_the_guarded_one():
    """`raw_handler` is optional so that adding it stayed additive for a `ToolSpec` built out of
    tree. Such a spec must still run: it loses `is_error` (core's guard answers the failure with a
    string before this edge sees it) but never raises into the turn."""

    async def boom(**kwargs):
        raise RuntimeError("connect failed to https://api.example/v1?token=SECRET")

    spec = ToolSpec(
        name="cal__go",
        method_name="go",
        description="Go.",
        parameters={"type": "object", "properties": {}},
        handler=_guarded(boom, tool_name="cal__go"),
    )
    assert spec.raw_handler is None

    result = await _as_sdk_tool(spec)[0].handler({})

    assert "is_error" not in result  # the guard already turned it into a value
    text = result["content"][0]["text"]
    assert text == "Tool cal__go failed: RuntimeError"
    assert "SECRET" not in text  # the sanitization holds on either path
