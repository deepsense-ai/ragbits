"""``rb2.UNSPECIFIED``: a declaration that declares no output schema (ADR 0243)."""

import pickle

import pytest
import rb2
from rb2.core.tool_declaration import UNSPECIFIED, declare_tool


class Envelope:
    """Stands in for an SDK result envelope whose schema is not what the model sees."""

    def __init__(self, value: str) -> None:
        self.value = value


async def lookup(query: str) -> Envelope:
    """Look something up.

    Args:
        query: What to look up.
    """
    return Envelope(query)


def test_unspecified_output_declares_no_output_schema() -> None:
    declaration = declare_tool(lookup, name="lookup", output_type=UNSPECIFIED)
    assert declaration.output_schema is None
    assert declaration.parameters["properties"]["query"]["description"] == "What to look up."


def test_unspecified_needs_no_return_annotation() -> None:
    async def unannotated(query: str):  # noqa: ANN202 — the point of the test
        return query

    with pytest.raises(TypeError, match="return annotation or output_type"):
        declare_tool(unannotated, name="unannotated")
    assert declare_tool(unannotated, name="unannotated", output_type=UNSPECIFIED).output_schema is None


async def test_bound_spec_keeps_the_unspecified_output_and_runs() -> None:
    spec = declare_tool(lookup, name="lookup", output_type=UNSPECIFIED).bind(lookup)
    assert spec.output_schema is None
    assert (await spec.handler(query="x")).value == "x"


def test_a_return_annotation_still_derives_a_schema() -> None:
    async def count(query: str) -> int:
        return len(query)

    assert declare_tool(count, name="count").output_schema == {"type": "integer"}


def test_the_sentinel_is_one_public_object() -> None:
    assert rb2.UNSPECIFIED is UNSPECIFIED
    assert repr(UNSPECIFIED) == "rb2.UNSPECIFIED"
    assert pickle.loads(pickle.dumps(UNSPECIFIED)) is UNSPECIFIED
