"""One compatibility gate over the final input schema, shared by both tool producers (ADR 0242).

The gate reads what ``declare_tool`` (and so ``describe_tools``) emits and accepts what every adapter
can serve. Its strict-mode rules are anchored here against the OpenAI Agents SDK itself: whatever
the SDK's ``function_schema`` refuses, the gate refuses too, and whatever the gate accepts, the SDK
builds.
"""

from __future__ import annotations

from enum import Enum
from typing import Annotated, Any, Literal

import pytest
from agents.exceptions import UserError
from agents.function_schema import function_schema
from pydantic import BaseModel, ConfigDict, Field
from rb2 import ToolSpec, declare_tool, validate_declarations
from rb2.core.tools import bind, describe_tools, validation_errors


class Address(BaseModel):
    city: str
    postcode: str | None = None


class Stop(BaseModel):
    address: Address = Field(description="Where the stop is.")
    notes: list[str] = []


class Tree(BaseModel):
    label: str
    children: list[Tree] = []


class Colour(str, Enum):
    RED = "red"
    BLUE = "blue"


class Loose(BaseModel):
    model_config = ConfigDict(extra="allow")
    a: int


# --- what every adapter serves ------------------------------------------------------------------


async def primitives(q: str, n: int = 3, ratio: float = 0.5, flag: bool = False) -> str:
    return q


async def optional_and_literal(note: str | None = None, kind: Literal["a", "b"] = "a") -> str:
    return kind


async def union(value: int | str) -> str:
    return str(value)


async def nested(stops: list[Stop], home: Address) -> str:
    return home.city


async def recursive(tree: Tree) -> str:
    return tree.label


async def enum(colour: Colour) -> str:
    return colour.value


async def bounded(count: Annotated[int, Field(ge=1, le=10)], code: Annotated[str, Field(pattern="^[A-Z]+$")]) -> str:
    return code


SERVABLE = [primitives, optional_and_literal, union, nested, recursive, enum, bounded]


@pytest.mark.parametrize("handler", SERVABLE, ids=lambda f: f.__name__)
def test_the_gate_accepts_what_every_adapter_serves(handler):
    assert validate_declarations([declare_tool(handler, name=handler.__name__)]) == []
    function_schema(handler, strict_json_schema=True)  # the OpenAI adapter's strict function_tool builds it


# --- what one adapter refuses -------------------------------------------------------------------


async def bare_dict(options: dict) -> str:
    return ""


async def typed_dict(labels: dict[str, str]) -> str:
    return ""


async def open_model(payload: Loose) -> str:
    return ""


async def dict_in_a_model_field(stop: StopWithExtras) -> str:
    return ""


class StopWithExtras(BaseModel):
    extras: dict[str, int] = {}


#: Refused by the OpenAI Agents SDK when it makes the strict schema — at run time, on that adapter.
SDK_REFUSED = [
    (bare_dict, "parameter 'options' is an object that accepts undeclared keys"),
    (typed_dict, "parameter 'labels' is an object that accepts undeclared keys"),
    (open_model, "parameter 'payload' (nested model 'Loose') is an object that accepts undeclared keys"),
    (dict_in_a_model_field, "parameter 'stop' at 'stop.extras' (nested model 'StopWithExtras')"),
]


@pytest.mark.parametrize(("handler", "expected"), SDK_REFUSED, ids=lambda v: getattr(v, "__name__", "msg"))
def test_the_gate_refuses_what_the_openai_sdk_refuses(handler, expected):
    with pytest.raises(UserError):
        function_schema(handler, strict_json_schema=True)
    problems = validate_declarations([declare_tool(handler, name=handler.__name__)])
    assert len(problems) == 1
    assert problems[0].startswith(f"tool {handler.__name__!r}: ")
    assert expected in problems[0]


async def anything(value: Any) -> str:
    return ""


async def bare_list(values: list) -> str:
    return ""


async def a_set(tags: set[str]) -> str:
    return ""


async def a_tuple(pair: tuple[int, str]) -> str:
    return ""


async def length_bound(name: Annotated[str, Field(max_length=20)]) -> str:
    return ""


#: Passed through by the SDK, refused by OpenAI's strict subset with a 400 mid-turn.
API_REFUSED = [
    (anything, "parameter 'value' accepts any value (no JSON type)"),
    (bare_list, "parameter 'values' at 'values[]' accepts any value"),
    (a_set, "parameter 'tags' uses `uniqueItems`"),
    (a_tuple, "parameter 'pair' uses `prefixItems`"),
    (length_bound, "parameter 'name' uses `maxLength`"),
]


@pytest.mark.parametrize(("handler", "expected"), API_REFUSED, ids=lambda v: getattr(v, "__name__", "msg"))
def test_the_gate_refuses_what_strict_mode_does_not_accept(handler, expected):
    problems = validate_declarations([declare_tool(handler, name=handler.__name__)])
    assert problems and all(p.startswith(f"tool {handler.__name__!r}: ") for p in problems)
    assert any(expected in p for p in problems)


# --- the schema's root, names, and hand-built specs -----------------------------------------------


async def _noop() -> str:
    return ""


def _spec(name: str, parameters: Any) -> ToolSpec:
    return ToolSpec(name=name, method_name=name, description="", parameters=parameters, handler=_noop)


def test_a_root_without_properties_is_refused_because_claude_would_misread_it():
    """``claude_agent_sdk.tool`` takes a dict as a schema only with a string ``type`` and ``properties``;
    any other dict it reads as a ``{name: python_type}`` map."""
    (problem,) = validate_declarations([_spec("t", {"type": "object"})])
    assert "root must be an object with `properties`" in problem


def test_a_root_union_is_refused():
    problems = validate_declarations([_spec("t", {"type": "object", "properties": {}, "anyOf": [{}, {}]})])
    assert any("root is a `anyOf`" in p for p in problems)


def test_an_unresolvable_ref_is_refused():
    schema = {"type": "object", "properties": {"x": {"$ref": "#/$defs/Missing"}}}
    (problem,) = validate_declarations([_spec("t", schema)])
    assert "parameter 'x' refers to '#/$defs/Missing'" in problem


def test_names_must_be_legal_and_unique():
    good = {"type": "object", "properties": {}}
    problems = validate_declarations([_spec("a" * 65, good), _spec("dup", good), _spec("dup", good)])
    assert any("is not a legal tool name" in p for p in problems)
    assert any("'dup' is declared more than once" in p for p in problems)


def test_a_hand_built_spec_with_a_plain_schema_passes():
    schema = {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}
    assert validate_declarations([_spec("t", schema)]) == []


# --- connection-style classes take the same path ----------------------------------------------------


class TripTools:
    def __init__(self, token: str) -> None:
        self._token = token

    async def plan(self, stops: list[Stop]) -> str:
        """Plan a trip.

        Args:
            stops: Where to go, in order.
        """
        assert all(isinstance(stop, Stop) for stop in stops)
        return " -> ".join(stop.address.city for stop in stops)


class DictTools:
    def __init__(self, token: str) -> None: ...

    async def tag(self, labels: dict[str, str]) -> str:
        """Tag."""
        return ""


def test_a_class_tool_may_take_a_nested_model():
    assert validation_errors({"trip": TripTools}) == []
    (tool,) = describe_tools(TripTools, "trip")
    assert tool.parameters["properties"]["stops"]["description"] == "Where to go, in order."


async def test_a_class_tool_receives_its_nested_model_as_the_model():
    (tool,) = describe_tools(TripTools, "trip")
    spec = bind(tool, TripTools("tok"))
    stops = [{"address": {"city": "Oslo"}}, {"address": {"city": "Bergen"}}]
    assert await spec.handler(stops=stops) == "Oslo -> Bergen"
    assert await spec.raw_handler(stops=stops) == "Oslo -> Bergen"


async def test_invalid_arguments_tell_the_model_which_and_why_but_not_the_input():
    (tool,) = describe_tools(TripTools, "trip")
    answer = await bind(tool, TripTools("tok")).handler(stops=[{"address": {"town": "sekret-value"}}])
    assert answer.startswith("Tool trip__plan was called with invalid arguments: ")
    assert "stops.0.address.city: Field required" in answer
    assert "sekret-value" not in answer


def test_validation_errors_uses_the_shared_gate_and_names_tool_and_parameter():
    (error,) = validation_errors({"tags": DictTools})
    assert error.startswith("connection 'tags': tool 'tags__tag': parameter 'labels' is an object")


def test_describe_tools_refuses_a_schema_some_adapter_cannot_serve():
    from rb2.core.tools import UnsupportedAnnotation

    with pytest.raises(UnsupportedAnnotation, match=r"DictTools\.tag: parameter 'labels'"):
        describe_tools(DictTools, "tags")
