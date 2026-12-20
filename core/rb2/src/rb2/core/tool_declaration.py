"""Explicit, inspectable declarations of application-owned tools.

:func:`declare_tool` needs only a function or unbound method. Binding happens after the
application has resolved dependencies and access. No SDK types or application policy live here.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import re
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any, Final, get_type_hints

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, create_model

from .tools import ToolAnnotations, ToolDescriptor, ToolSpec, _arg_docs, guarded, screened, tool_annotations_of


class _Unspecified:
    """The type of :data:`UNSPECIFIED`; one instance, compared by identity."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "rb2.UNSPECIFIED"

    def __reduce__(self) -> str:
        return "UNSPECIFIED"


_INFER_OUTPUT: Final = object()

#: A tool name every adapter and client accepts.
_NAME: Final = re.compile(r"[a-zA-Z0-9_-]{1,64}")

UNSPECIFIED: Final = _Unspecified()
"""``declare_tool(..., output_type=UNSPECIFIED)``: the tool declares no output schema.

For a handler whose return annotation is an SDK envelope (Pydantic AI's bare ``ToolReturn``)
rather than the value the model sees: the declaration's ``output_schema`` is ``None``, "not
declared", instead of the envelope's schema.
"""


@dataclass(frozen=True)
class ToolDeclaration(ToolDescriptor):
    """A typed callable's contract, independent of its clients and runtime context.

    Made by :func:`declare_tool`. ``output_schema`` describes successful Python return values,
    before an adapter's serialization. Guarded failures return text.
    """

    input_model: type[BaseModel]

    def bind(self, handler: Callable[..., Any]) -> ToolSpec:
        """Bind a dependency/context-bound handler with argument validation and core guards.

        Arguments are validated and converted to their declared Python types (including
        nested models). Return objects are preserved, including application result metadata.
        Sync functions run in a worker thread. Cancellation of async functions propagates.
        """

        @functools.wraps(handler)
        async def invoke(values: BaseModel) -> Any:
            kwargs = {key: getattr(values, key) for key in type(values).model_fields}
            if inspect.iscoroutinefunction(handler):
                return await handler(**kwargs)
            result = await asyncio.to_thread(handler, **kwargs)
            return await result if inspect.isawaitable(result) else result

        return self._bind_validated(invoke)

    def _bind_validated(self, handler: Callable[[BaseModel], Any]) -> ToolSpec:
        """Keep the original validated instance for consumers that take a model."""

        @functools.wraps(handler)
        async def invoke(**arguments: Any) -> Any:
            return await handler(self.input_model.model_validate(arguments))

        raw = screened(invoke, tool_name=self.name)
        return ToolSpec(
            name=self.name,
            method_name=self.method_name,
            description=self.description,
            parameters=self.parameters,
            output_schema=self.output_schema,
            annotations=self.annotations,
            handler=guarded(raw, tool_name=self.name),
            raw_handler=raw,
        )


def declare_tool(
    handler: Callable[..., Any],
    *,
    name: str | None = None,
    description: str | None = None,
    hidden_parameters: Collection[str] = frozenset(),
    output_type: Any = _INFER_OUTPUT,
    annotations: ToolAnnotations | None = None,
) -> ToolDeclaration:
    """Declare a callable as a tool without invoking it or constructing its owner.

    Hidden parameters must be supplied by the application when binding; they never become model
    arguments. Unbound ``self`` is automatically hidden. Variadic and positional-only public
    arguments are rejected because invocation uses a JSON object. An explicit ``output_type``
    describes the model-visible value when the handler returns an SDK-specific result envelope;
    :data:`UNSPECIFIED` declares none, and ``output_schema`` is then ``None``.
    ``annotations`` default to those ``rb2.annotate_tool`` put on ``handler``.

    ``name`` defaults to the handler's own ``__name__`` when that is an ordinary function name
    (``find_order``). A lambda, a ``functools.partial`` or any other callable without one needs an
    explicit ``name``, which is also how a tool gets an alias (``name="orders__find"``).
    """
    if name is None:
        name = _inferred_name(handler)
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise ValueError(f"Invalid tool name: {name!r}")
    if isinstance(hidden_parameters, str):
        raise TypeError("hidden_parameters must be a collection of parameter names")
    hidden = frozenset(hidden_parameters)
    signature = inspect.signature(handler)
    unknown = hidden - signature.parameters.keys()
    if unknown:
        raise ValueError(f"{name}: unknown hidden parameters: {sorted(unknown)}")
    hints = get_type_hints(handler, include_extras=True)
    doc = inspect.getdoc(handler) or ""
    docs = _arg_docs(doc)
    fields: dict[str, Any] = {}
    for key, parameter in signature.parameters.items():
        if key == "self" or key in hidden:
            continue
        if parameter.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            raise TypeError(f"{name}: parameter {key!r} must be a named argument")
        if key not in hints:
            raise TypeError(f"{name}: parameter {key!r} needs a type annotation")
        default = ... if parameter.default is inspect.Parameter.empty else parameter.default
        fields[key] = (hints[key], Field(default=default, description=docs.get(key)))
    model = create_model(f"{name}Input", __config__=ConfigDict(extra="forbid"), **fields)
    result_type = hints.get("return", inspect.Signature.empty) if output_type is _INFER_OUTPUT else output_type
    if result_type is inspect.Signature.empty:
        raise TypeError(f"{name}: a return annotation or output_type is required")
    output_schema = None if result_type is UNSPECIFIED else TypeAdapter(result_type).json_schema(mode="serialization")
    return ToolDeclaration(
        name=name,
        method_name=getattr(handler, "__name__", name),
        description=description if description is not None else doc.split("\n\n", 1)[0],
        parameters=model.model_json_schema(),
        output_schema=output_schema,
        input_model=model,
        annotations=annotations if annotations is not None else tool_annotations_of(handler),
    )


def _inferred_name(handler: Callable[..., Any]) -> str:
    """``handler.__name__`` when it is an ordinary function name and a valid tool name."""
    inferred = getattr(handler, "__name__", None)
    if not isinstance(inferred, str) or not inferred.isidentifier() or not _NAME.fullmatch(inferred):
        raise ValueError(f"cannot infer a tool name from {handler!r}; pass name=")
    return inferred
