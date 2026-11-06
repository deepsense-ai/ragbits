"""Tool annotations (ADR 0241): claimed once on the tool, carried by every descriptor and spec."""

from __future__ import annotations

import pytest
from rb2 import ToolAnnotations, annotate_tool, declare_tool
from rb2.core.tools import bind, describe_tools


class _Tools:
    def __init__(self, token: str) -> None:
        self._token = token

    @annotate_tool(title="Look up", read_only=True, scope="lookup:read")
    async def look_up(self, key: str) -> str:
        """Look a key up."""
        return key

    async def plain(self) -> str:
        """No claims."""
        return "plain"


def test_nothing_is_claimed_by_default() -> None:
    assert ToolAnnotations() == ToolAnnotations(
        title=None, group=None, read_only=None, destructive=None, idempotent=None, open_world=None, scope=None
    )


def test_discovery_reads_the_method_and_groups_under_the_qualifier() -> None:
    described = {tool.method_name: tool for tool in describe_tools(_Tools, "lookup")}

    assert described["look_up"].annotations == ToolAnnotations(
        title="Look up", group="lookup", read_only=True, scope="lookup:read"
    )
    assert described["plain"].annotations == ToolAnnotations(group="lookup")


def test_a_claimed_group_wins_over_the_qualifier() -> None:
    class Grouped:
        def __init__(self, token: str) -> None: ...

        @annotate_tool(group="Lookups")
        async def find(self, key: str) -> str:
            """Find."""
            return key

    assert describe_tools(Grouped, "q")[0].annotations.group == "Lookups"


def test_binding_carries_the_annotations_into_the_spec() -> None:
    tool = next(t for t in describe_tools(_Tools, "lookup") if t.method_name == "look_up")

    assert bind(tool, _Tools("t")).annotations == tool.annotations


def test_a_declaration_takes_explicit_annotations_or_the_handlers() -> None:
    async def send(text: str) -> str:
        """Send."""
        return text

    explicit = declare_tool(send, name="send", annotations=ToolAnnotations(title="Send", destructive=True))
    marked = declare_tool(annotate_tool(title="Send it")(send), name="send")

    assert explicit.annotations.destructive is True
    assert explicit.bind(send).annotations == explicit.annotations
    assert marked.annotations == ToolAnnotations(title="Send it")


def test_defaulted_fills_only_what_is_unclaimed() -> None:
    claimed = ToolAnnotations(title="Mine")

    assert claimed.defaulted(title="Theirs", group="G") == ToolAnnotations(title="Mine", group="G")
    with pytest.raises(TypeError):
        claimed.defaulted(colour="red")
