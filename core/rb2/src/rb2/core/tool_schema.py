"""The one compatibility gate over a tool's input schema — what every adapter can serve (ADR 0242).

Both tool producers end in a JSON Schema: an application's :func:`~rb2.declare_tool` and a
connection-style class read by :func:`~rb2.core.tools.describe_tools` (which declares each method
the same way). The gate therefore reads that **final schema**, not Python annotations, and accepts
what *every* adapter can serve — the intersection, never the union:

* **OpenAI** (``rb2-adapters-openai``) makes every tool a strict ``function_tool``. The Agents SDK's
  ``ensure_strict_json_schema`` refuses an object that admits undeclared keys (a ``dict``, a model
  with ``extra="allow"``) and a ``$ref`` carrying constraining siblings; the API's strict subset
  refuses a property with no JSON type, multi-entry ``allOf``, ``not``/``if``, tuple-shaped arrays
  and the keywords in :data:`_STRICT_UNSUPPORTED`. Nested models (``$defs`` + local ``$ref``),
  unions (``anyOf``) and nullable values are within it.
* **Claude** (``rb2-adapters-claude``) hands ``ToolSpec.parameters`` to ``claude_agent_sdk.tool``,
  which takes a dict as a schema only when its root has a string ``type`` *and* ``properties`` —
  anything else it silently reads as a ``{name: python_type}`` map. The Messages API also refuses a
  root ``anyOf``/``oneOf``/``allOf``.
* **Pydantic AI** and **ragbits** serve any schema Pydantic emits: both pass ``parameters`` through
  as data (Pydantic AI through ``Tool.from_schema``, ADR 0243).

The rules are structural and run without an SDK import, so core stays SDK-free. Provider-side
limits that depend on account or model (total property counts, nesting depth) are not checked.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .tools import ToolDescriptor

# The tightest limit across the SDKs we serve: OpenAI hard-caps a function name at 64 chars and
# allows only [a-zA-Z0-9_-]. A name core hands out must be legal everywhere, so this is the bar.
MAX_TOOL_NAME = 64
TOOL_NAME_RE = re.compile(rf"^[a-zA-Z0-9_-]{{1,{MAX_TOOL_NAME}}}$")

#: Keywords that may sit beside a ``$ref`` without constraining it — the Agents SDK's own list
#: (``agents.strict_schema._REF_NON_CONSTRAINING_SIBLINGS``). Anything else beside a ``$ref`` makes
#: strict conversion raise.
_REF_SIBLINGS = frozenset(
    {
        "$anchor",
        "$comment",
        "$defs",
        "$schema",
        "contentEncoding",
        "contentMediaType",
        "contentSchema",
        "default",
        "definitions",
        "deprecated",
        "description",
        "examples",
        "readOnly",
        "title",
        "writeOnly",
    }
)

#: What makes a schema typed: without any of these a property accepts any JSON value, which a
#: strict function tool refuses (``schema must have a 'type' key``).
_TYPED_BY = ("type", "anyOf", "oneOf", "allOf", "$ref", "enum", "const")

#: Keywords outside OpenAI's strict Structured Outputs subset, each with how to do without it. The
#: SDK passes them through and the API answers ``400`` mid-turn. Pydantic emits the first group from
#: ordinary annotations (``set[...]``, ``tuple[int, str]``, ``Field(min_length=...)``).
_STRICT_UNSUPPORTED: dict[str, str] = {
    "uniqueItems": "a set — take a list[...] and de-duplicate in the tool",
    "prefixItems": "a fixed-length tuple — take a list[...] or a nested model with named fields",
    "minLength": "a string length bound — check the length in the tool",
    "maxLength": "a string length bound — check the length in the tool",
    "patternProperties": "an object keyed by pattern — use a nested model with declared fields",
    "propertyNames": "constrained object keys — use a nested model with declared fields",
    "unevaluatedProperties": "use a nested model with declared fields",
    "unevaluatedItems": "use list[...] of one item type",
    "minProperties": "an object size bound — check it in the tool",
    "maxProperties": "an object size bound — check it in the tool",
    "contains": "use list[...] of one item type and check membership in the tool",
    "minContains": "check membership in the tool",
    "maxContains": "check membership in the tool",
    "not": "a negated schema — check the condition in the tool",
    "if": "a conditional schema — check the condition in the tool",
    "then": "a conditional schema — check the condition in the tool",
    "else": "a conditional schema — check the condition in the tool",
    "dependentRequired": "a conditional requirement — check it in the tool",
    "dependentSchemas": "a conditional schema — check it in the tool",
}

_SERVE_HINT = "which the OpenAI adapter cannot serve (its function tools run in strict mode)"


def validate_declarations(declarations: Iterable[ToolDescriptor]) -> list[str]:
    """Every reason these tools could not be served on every adapter, as lines; ``[]`` when none.

    Reads each tool's ``name`` and final ``parameters`` schema — a :class:`~rb2.ToolDeclaration`,
    a described or bound :class:`~rb2.ToolSpec`, anything shaped like a
    :class:`~rb2.ToolDescriptor`. Checks that each name is legal for the strictest SDK and unique
    in the set, and that each schema stays inside what every adapter accepts. A producer calls it at
    boot so a tool one SDK would refuse fails the server start rather than a user's turn on that
    SDK; every problem is returned at once, each naming the tool and the parameter.
    """
    problems: list[str] = []
    seen: set[str] = set()
    for tool in declarations:
        name = tool.name
        if not TOOL_NAME_RE.match(name):
            problems.append(
                f"tool name {name!r} ({len(name)} chars) is not a legal tool name — it must match "
                f"[a-zA-Z0-9_-] and be at most {MAX_TOOL_NAME} characters"
            )
        if name in seen:
            problems.append(f"tool name {name!r} is declared more than once")
        seen.add(name)
        problems.extend(f"tool {name!r}: {problem}" for problem in schema_problems(tool.parameters))
    return problems


def schema_problems(schema: Any) -> list[str]:
    """Every reason one tool input schema could not be served on every adapter; ``[]`` when none.

    Lines name the parameter (and the nested field and model, when the problem is inside one) but
    not the tool — :func:`validate_declarations` and :func:`~rb2.core.tools.describe_tools` add
    their own prefix.
    """
    if not isinstance(schema, Mapping):
        return [f"the input schema is not a JSON object ({type(schema).__name__})"]
    walker = _Walker(schema)
    walker.root()
    return list(dict.fromkeys(walker.problems))  # one line per problem, even when a model is reused


class _Walker:
    """One pass over a schema, reached through its parameters so every line can name one."""

    def __init__(self, root: Mapping[str, Any]) -> None:
        self.root_schema = root
        self.problems: list[str] = []
        self.reached_defs: set[str] = set()

    def root(self) -> None:
        schema = self.root_schema
        for keyword in ("anyOf", "oneOf", "allOf"):
            if keyword in schema:
                self.problems.append(
                    f"the input schema's root is a `{keyword}`; every adapter needs one object of named "
                    "parameters at the root — take the alternatives as one parameter instead"
                )
        if schema.get("type") != "object" or not isinstance(schema.get("properties"), Mapping):
            self.problems.append(
                "the input schema's root must be an object with `properties` (`type: object`); the "
                "Claude adapter reads any other dict as a name→type map and loses the schema"
            )
            return
        if schema.get("additionalProperties", False) is not False:
            self.problems.append(f"the input schema accepts undeclared arguments, {_SERVE_HINT}")
        self._keywords(schema, "the input schema")
        for param, sub in schema["properties"].items():
            self._node(sub, _Place(param, param, None), refs=())
        for def_key in ("$defs", "definitions"):
            defs = schema.get(def_key)
            if isinstance(defs, Mapping):
                for model, sub in defs.items():
                    if f"#/{def_key}/{model}" not in self.reached_defs:
                        self._node(sub, _Place(None, model, model), refs=(f"#/{def_key}/{model}",))

    def _node(self, schema: Any, place: _Place, *, refs: tuple[str, ...]) -> None:
        if not isinstance(schema, Mapping):
            if schema is True:  # JSON Schema's "anything"
                self._say(place, "accepts any value, " + _SERVE_HINT + " — give it a concrete type")
            elif schema is not False:
                self._say(place, f"has a schema that is not a JSON object ({type(schema).__name__})")
            return

        self._keywords(schema, None, place)

        ref = schema.get("$ref")
        if ref is not None:
            self._ref(schema, ref, place, refs)

        if not any(key in schema for key in _TYPED_BY):
            self._say(
                place,
                f"accepts any value (no JSON type), {_SERVE_HINT} — give it a concrete type, and "
                "parameterize a bare container (e.g. list[str] rather than list)",
            )

        types = schema.get("type")
        type_set = set(types) if isinstance(types, list) else {types}
        properties = schema.get("properties")
        if "object" in type_set or isinstance(properties, Mapping):
            extra = schema.get("additionalProperties", False)
            if extra is not False:
                self._say(
                    place,
                    "is an object that accepts undeclared keys (a dict, a mapping, or a model with "
                    f"extra='allow'), {_SERVE_HINT}. Use a nested model with declared fields, take the "
                    "fields as separate parameters, or take a JSON string the tool parses itself",
                )
        if isinstance(properties, Mapping):
            for key, sub in properties.items():
                self._node(sub, place.field(key), refs=refs)

        items = schema.get("items")
        if isinstance(items, Mapping) or items is True:
            self._node(items, place.item(), refs=refs)
        elif isinstance(items, list):
            self._say(place, "is a tuple-shaped array (`items` as a list), " + _SERVE_HINT)

        all_of = schema.get("allOf")
        if isinstance(all_of, list) and len(all_of) > 1:
            self._say(place, f"is an intersection (`allOf` of {len(all_of)} schemas), {_SERVE_HINT}")
        for keyword in ("anyOf", "oneOf", "allOf"):
            variants = schema.get(keyword)
            if isinstance(variants, list):
                for variant in variants:
                    self._node(variant, place, refs=refs)

    def _ref(self, schema: Mapping[str, Any], ref: Any, place: _Place, refs: tuple[str, ...]) -> None:
        siblings = sorted(set(schema) - {"$ref"} - _REF_SIBLINGS)
        if siblings:
            self._say(
                place,
                f"is a `$ref` with constraining keywords beside it ({', '.join(siblings)}), {_SERVE_HINT}",
            )
        target = self._resolve(ref)
        if target is None:
            self._say(place, f"refers to {ref!r}, which is not a definition in this schema")
            return
        if ref in refs:
            return  # a recursive model: its body is already being walked
        self.reached_defs.add(ref)
        model = ref.rsplit("/", 1)[-1]
        self._node(target, place.within(model), refs=(*refs, ref))

    def _resolve(self, ref: Any) -> Any:
        if not isinstance(ref, str) or not ref.startswith("#/"):
            return None
        node: Any = self.root_schema
        for raw in ref[2:].split("/"):
            key = raw.replace("~1", "/").replace("~0", "~")
            if not isinstance(node, Mapping) or key not in node:
                return None
            node = node[key]
        return node

    def _keywords(self, schema: Mapping[str, Any], subject: str | None, place: _Place | None = None) -> None:
        for keyword, hint in _STRICT_UNSUPPORTED.items():
            if keyword in schema:
                text = f"uses `{keyword}` ({hint}), which OpenAI's strict function tools refuse"
                if place is None:
                    self.problems.append(f"{subject} {text}")
                else:
                    self._say(place, text)

    def _say(self, place: _Place, text: str) -> None:
        self.problems.append(f"{place.describe()} {text}")


class _Place:
    """Where in the schema a node sits, said in the author's terms: parameter, field path, model."""

    __slots__ = ("model", "param", "trail")

    def __init__(self, param: str | None, trail: str, model: str | None) -> None:
        self.param = param
        self.trail = trail
        self.model = model

    def field(self, key: str) -> _Place:
        return _Place(self.param, f"{self.trail}.{key}", self.model)

    def item(self) -> _Place:
        return _Place(self.param, f"{self.trail}[]", self.model)

    def within(self, model: str) -> _Place:
        return _Place(self.param, self.trail, model)

    def describe(self) -> str:
        if self.param is None:  # a definition no parameter reached
            return f"nested model {self.trail!r}"
        where = f"parameter {self.param!r}"
        if self.trail != self.param:
            where += f" at {self.trail!r}"
        if self.model is not None:
            where += f" (nested model {self.model!r})"
        return where
