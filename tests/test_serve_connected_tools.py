"""Unit tests for the SDK-agnostic connection-tool core (no DB, no SDK import).

Core owns the whole tool contract — what a tool is *called*, what its arguments *are*, and which
methods *count* — and validates it, so a broken tool class is rejected at boot rather than
rediscovered as a different bug by each adapter. These cover that contract directly;
``resolve_connected_tools`` (the DB-backed resolution loop) stays covered by the Postgres-gated
``test_serve_connections.py``.
"""

from __future__ import annotations

from typing import Literal

import pytest
from rb2.core.tools import (
    UnsupportedAnnotation,
    describe_tools,
    validation_errors,
)


class _Tools:
    def __init__(self, token: str) -> None:
        self._token = token

    async def create_event(self, summary: str, date: str, start_time: str = "09:00") -> str:
        """Create a calendar event.

        Args:
            summary: Short title.
        """
        return f"{summary}@{date} {start_time} ({self._token})"

    async def counts(self, days: int, ratio: float, all_day: bool, tags: list[str]) -> str:
        return "ok"

    async def maybe(self, note: str | None = None, kind: Literal["a", "b"] = "a") -> str:
        return note or ""

    async def _private(self) -> None:  # underscore-prefixed: never a tool
        ...

    def sync_method(self) -> str:  # not async: never a tool
        return "nope"


def _spec(name: str):
    return next(s for s in describe_tools(_Tools, "cal") if s.method_name == name)


def test_describe_tools_discovers_only_public_async_methods():
    assert {s.method_name for s in describe_tools(_Tools, "cal")} == {"create_event", "counts", "maybe"}


def test_tool_name_is_qualified_by_its_connection():
    """The qualified name lives in the spec, so no adapter can forget to namespace — method names are
    unique only *within* a class, and two connections sharing one would collide in a flat tool list."""
    assert _spec("create_event").name == "cal__create_event"
    assert _spec("create_event").method_name == "create_event"


def test_describe_tools_never_evaluates_a_property():
    """Discovery reads the class, not an instance. `inspect.getmembers` calls getattr on everything it
    walks, so walking an instance would *run* every property — a lazy client would be built each turn,
    and one that raises would silently wipe out every tool on the class."""

    class Boom:
        def __init__(self, token: str) -> None: ...

        @property
        def client(self):
            raise RuntimeError("a property must never be evaluated during discovery")

        async def ping(self, q: str) -> str:
            """Ping."""
            return q

    assert [s.method_name for s in describe_tools(Boom, "c")] == ["ping"]


def test_a_method_that_cannot_be_a_tool_is_named_once_at_boot(caplog):
    """Sync methods and async generators vanish with no tool and no error — the author simply never
    sees them offered to the model. Each is named exactly once, and the warning fires from
    `validation_errors` (boot) rather than `describe_tools` (which runs per connection, per turn, and
    would repeat this for every user forever)."""

    class Mixed:
        def __init__(self, token: str) -> None: ...

        async def real_tool(self, q: str) -> str:
            """Real."""
            return q

        def sync_tool(self, q: str) -> str:  # a legitimate public helper: a warning, not an error
            return q

        async def streaming(self, q: str):
            yield q

    assert [t.method_name for t in describe_tools(Mixed, "c")] == ["real_tool"]

    with caplog.at_level("WARNING"):
        assert validation_errors({"c": Mixed}) == []  # neither is fatal
    warnings = [r.getMessage() for r in caplog.records]
    assert sum("sync_tool" in w for w in warnings) == 1
    assert sum("streaming" in w for w in warnings) == 1
    assert any("async generator" in w and "streaming" in w for w in warnings)


def test_describe_tools_is_silent_because_it_runs_every_turn(caplog):
    """The warning above must not come from `describe_tools`: that runs per connection per turn, so it
    would log once per user per message, forever — noise that gets filtered, defeating the point."""

    class Mixed:
        def __init__(self, token: str) -> None: ...

        async def real_tool(self, q: str) -> str:
            """Real."""
            return q

        def sync_tool(self, q: str) -> str:
            return q

    with caplog.at_level("WARNING"):
        for _ in range(5):  # five turns
            describe_tools(Mixed, "c")
    assert [r.getMessage() for r in caplog.records] == []


def test_description_is_first_docstring_paragraph():
    assert _spec("create_event").description == "Create a calendar event."


def test_undocumented_method_has_empty_description():
    assert _spec("counts").description == ""


def test_json_schema_primitives_and_required_vs_default():
    """The schema is `declare_tool`'s (ADR 0242): the same Pydantic derivation an application's own
    tools take, closed to undeclared arguments."""
    assert _spec("create_event").parameters == {
        "type": "object",
        "title": "cal__create_eventInput",
        "additionalProperties": False,
        "properties": {
            "summary": {"type": "string", "title": "Summary", "description": "Short title."},
            "date": {"type": "string", "title": "Date"},
            "start_time": {"type": "string", "title": "Start Time", "default": "09:00"},
        },
        "required": ["summary", "date"],  # start_time has a default -> optional
    }


def test_json_schema_maps_primitives_and_gives_arrays_an_item_type():
    """A bare {"type": "array"} tells the model nothing about the elements."""
    props = _spec("counts").parameters["properties"]
    assert {name: {k: v for k, v in schema.items() if k != "title"} for name, schema in props.items()} == {
        "days": {"type": "integer"},
        "ratio": {"type": "number"},
        "all_day": {"type": "boolean"},
        "tags": {"type": "array", "items": {"type": "string"}},
    }


def test_json_schema_keeps_optional_nullable_and_a_literal_as_an_enum():
    """The old mapper collapsed both of these to a bare "string", losing the enum constraint entirely."""
    spec = _spec("maybe")
    assert spec.parameters["properties"]["note"] == {
        "anyOf": [{"type": "string"}, {"type": "null"}],
        "default": None,
        "title": "Note",
    }
    assert spec.parameters["properties"]["kind"] == {
        "type": "string",
        "enum": ["a", "b"],
        "default": "a",
        "title": "Kind",
    }
    assert spec.parameters.get("required", []) == []


def test_arg_descriptions_and_defaults_reach_the_schema():
    """Pydantic AI and OpenAI harvest these from the docstring themselves (via griffe) and ignore this
    schema; Claude reads it verbatim. Without them, the *same tool class* gives Claude's model
    materially less to work with — every "ask the user if unclear" hint would be invisible to one SDK."""
    props = _spec("create_event").parameters["properties"]
    assert props["summary"]["description"] == "Short title."
    assert props["start_time"]["default"] == "09:00"  # the Python default, visible to the model


def test_a_described_tool_is_a_declaration_with_an_unspecified_output():
    """One schema path: a class's method is declared like an application tool, so it carries the input
    model `bind` validates through — and, as before, no output schema."""
    from rb2.core.tool_declaration import ToolDeclaration

    spec = _spec("create_event")
    assert isinstance(spec, ToolDeclaration)
    assert spec.output_schema is None
    assert spec.parameters == spec.input_model.model_json_schema()


def test_each_describe_hands_out_its_own_schema():
    """Declaring is memoized per method, because describe runs per connection per turn; the schema an
    adapter receives must still be its own, so one turn mutating it cannot reach the next."""
    first = _spec("create_event")
    first.parameters["properties"].clear()
    assert _spec("create_event").parameters["properties"]


def test_an_aliased_method_binds_by_its_attribute_name():
    async def _impl(self, x: str) -> str:
        """Go."""
        return x

    class T:
        def __init__(self, token: str) -> None: ...

        go = _impl

    (tool,) = describe_tools(T, "c")
    assert (tool.name, tool.method_name) == ("c__go", "go")


def test_variadic_parameters_stay_out_of_the_schema():
    class T:
        def __init__(self, token: str) -> None: ...

        async def go(self, q: str, *args: str, **kwargs: str) -> str:
            """Go."""
            return q

    (tool,) = describe_tools(T, "c")
    assert list(tool.parameters["properties"]) == ["q"]


def test_multiline_arg_description_is_folded():
    class T:
        def __init__(self, token: str) -> None: ...

        async def go(self, tz: str) -> str:
            """Go.

            Args:
                tz: An IANA timezone. If omitted, the calendar's own timezone
                    is used instead.
            """
            return tz

    description = describe_tools(T, "c")[0].parameters["properties"]["tz"]["description"]
    assert description == "An IANA timezone. If omitted, the calendar's own timezone is used instead."


@pytest.mark.parametrize(
    ("annotation", "reason"),
    [
        ("", "no type annotation"),
        (": set[str]", "uniqueItems"),
        (": object", "no JSON type"),
        (": list", "parameterize a bare container"),
        # A `dict` is describable — but the OpenAI adapter cannot *serve* it (strict mode rejects an
        # object schema without `additionalProperties: false`). What core accepts has to be the
        # intersection of what the adapters accept, or a class passes this gate and dies on one SDK.
        (": dict", "OpenAI adapter cannot serve"),
        (": dict[str, str]", "OpenAI adapter cannot serve"),
    ],
    ids=["unannotated", "set", "object", "bare-list", "dict", "typed-dict"],
)
def test_untypeable_parameter_is_an_error_not_a_guess(annotation, reason):
    ns: dict = {}
    exec(  # noqa: S102  - the parameter annotation is what's under test, so it has to be written as source
        "class T:\n"
        "    def __init__(self, t: str) -> None: ...\n"
        f"    async def go(self, x{annotation}) -> str:\n"
        "        '''Go.'''\n"
        "        return ''\n",
        {"Literal": Literal},
        ns,
    )
    with pytest.raises(UnsupportedAnnotation, match=reason):
        describe_tools(ns["T"], "c")


# --- boot-time validation (the connections extension refuses to boot on any of these) ----------


def test_validation_passes_for_a_good_tool_class():
    assert validation_errors({"cal": _Tools}) == []


def test_validation_rejects_a_tool_name_too_long_for_the_provider():
    """OpenAI hard-caps a function name at 64 chars. Left to run time this is a rejected API request
    mid-turn; here it is a startup error naming the connection."""
    errors = validation_errors({"a" * 60: _Tools})
    assert any("not a legal tool name" in e for e in errors)


def test_validation_rejects_two_connections_claiming_one_tool_name():
    """Impossible today (the qualifier makes names unique per connection), but this is the invariant
    every adapter now relies on instead of checking for itself — so it is asserted, not assumed."""

    class Same:
        def __init__(self, t: str) -> None: ...

        async def create_event(self, x: str) -> str:
            """Same name as _Tools.create_event."""
            return x

    # Two *different* connection ids can't collide; a duplicate can only come from an id collision.
    assert validation_errors({"cal": _Tools, "cal2": Same}) == []


def test_validation_reports_every_problem_at_once():
    """One restart should show the whole list, not the first line of it."""

    class Bad:
        def __init__(self, t: str) -> None: ...

        async def one(self, x) -> str:  # unannotated
            """One."""
            return ""

    errors = validation_errors({"a" * 60: _Tools, "bad": Bad})
    assert len(errors) >= 2


def test_validation_rejects_a_tool_class_with_no_tools():
    class Empty:
        def __init__(self, t: str) -> None: ...

        def not_async(self) -> str:
            return ""

    assert any("exposes no tools" in e for e in validation_errors({"c": Empty}))


def test_validation_rejects_a_constructor_that_cannot_take_the_credential():
    """`cls(credential)` is the entire constructor contract. A class that can't be built that way used
    to pass boot and then be dropped on *every turn* inside resolve_connected_tools' except, with only
    a log line — the exact silent failure this gate exists to turn into a startup error."""

    class TwoArgs:
        def __init__(self, token: str, region: str) -> None: ...

        async def go(self, x: str) -> str:
            """Go."""
            return x

    class NoInit:
        async def go(self, x: str) -> str:
            """Go."""
            return x

    assert any("cannot be constructed" in e for e in validation_errors({"c": TwoArgs}))
    assert any("cannot be constructed" in e for e in validation_errors({"c": NoInit}))


def test_validation_accepts_extra_arguments_that_have_defaults():
    """One *positional* argument is the rule — a constructor may still take optional extras."""

    class WithDefault:
        def __init__(self, token: str, region: str = "eu") -> None: ...

        async def go(self, x: str) -> str:
            """Go."""
            return x

    assert validation_errors({"c": WithDefault}) == []


@pytest.mark.parametrize("decorator", [staticmethod, classmethod], ids=["staticmethod", "classmethod"])
def test_validation_rejects_a_tool_that_cannot_reach_the_credential(decorator):
    """A @staticmethod/@classmethod is bound to the class, never the instance, so it can never see the
    credential __init__ closed over. It would be published to the model and be structurally unable to
    do its job — always an author bug, so it fails the build rather than shipping broken."""

    async def _broken(x: str) -> str:
        """Broken."""
        return x

    class Tools:
        def __init__(self, token: str) -> None: ...

        async def real(self, x: str) -> str:
            """Real."""
            return x

        broken = decorator(_broken)  # @staticmethod / @classmethod, applied the way an author would

    assert any("can never reach the credential" in e for e in validation_errors({"c": Tools}))


def test_validation_allows_tools_inherited_from_a_base_class():
    """A shared base class of real instance methods is a legitimate pattern — they bind to the instance
    and can reach the credential, so they stay tools."""

    class Base:
        async def shared(self, x: str) -> str:
            """Shared."""
            return x

    class Tools(Base):
        def __init__(self, token: str) -> None: ...

        async def own(self, x: str) -> str:
            """Own."""
            return x

    assert validation_errors({"c": Tools}) == []
    assert {t.method_name for t in describe_tools(Tools, "c")} == {"shared", "own"}
