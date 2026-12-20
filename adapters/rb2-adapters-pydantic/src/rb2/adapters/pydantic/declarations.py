"""Declare a Pydantic AI ``Tool`` as a Ragbits ``ToolDeclaration``, and bind it for one call.

An application on Pydantic AI already has its tools as ``pydantic_ai.Tool`` objects — a function, a
name, a description, perhaps a ``RunContext`` first argument and a ``ToolReturn`` envelope. The
console and every other reader of ``ToolDeclaration`` want the same tool's typed contract.
:func:`declare_pydantic_tool` is that translation, done once here instead of by hand in each
application; :func:`bind_pydantic_tool` runs the tool outside an agent run through the declaration,
so the arguments are validated exactly as the declaration says.
"""

from __future__ import annotations

import inspect
import types
from collections.abc import Collection
from functools import partial
from typing import Any, Union, get_args, get_origin, get_type_hints

from pydantic_ai import RunContext, Tool
from pydantic_ai.messages import ToolReturn
from rb2.adapter import UNSPECIFIED, ToolDeclaration, ToolSpec, declare_tool

_NOT_GIVEN: Any = object()


def declare_pydantic_tool(
    tool: Tool[Any],
    *,
    name: str | None = None,
    description: str | None = None,
    hidden_parameters: Collection[str] = (),
    output_type: Any = _NOT_GIVEN,
    **declare_kwargs: Any,
) -> ToolDeclaration:
    """The Ragbits declaration of a Pydantic AI tool's function, as the tool presents it.

    The name and description are the tool's unless given. A ``RunContext`` first argument
    (``tool.takes_ctx``) is hidden: it is never a tool argument, and :func:`bind_pydantic_tool`
    supplies it. ``hidden_parameters`` hides further trusted arguments the caller binds itself.

    The output schema describes what the model sees, not Pydantic AI's envelope: a bare
    ``ToolReturn`` return annotation declares no output (``rb2.UNSPECIFIED``, so
    ``output_schema`` is ``None``), ``ToolReturn[X]`` declares ``X``, and in a union each
    ``ToolReturn`` member is replaced the same way (a bare one makes the whole output unspecified).
    An explicit ``output_type`` always wins. Any other keyword goes to ``rb2.declare_tool``.
    """
    function = tool.function
    if isinstance(hidden_parameters, str):
        raise TypeError("hidden_parameters must be a collection of parameter names")
    hidden = set(hidden_parameters)
    if tool.takes_ctx:
        hidden.update(list(inspect.signature(function).parameters)[:1])
    if output_type is _NOT_GIVEN:
        output_type = _model_visible_output(function)
    if output_type is not _NOT_GIVEN:
        declare_kwargs["output_type"] = output_type
    return declare_tool(
        function,
        name=name if name is not None else tool.name,
        description=description if description is not None else tool.description,
        hidden_parameters=frozenset(hidden),
        **declare_kwargs,
    )


def bind_pydantic_tool(tool: Tool[Any], run_ctx: RunContext[Any] | None = None, **declare_kwargs: Any) -> ToolSpec:
    """A Pydantic AI tool bound for one call outside an agent run, through its declaration.

    The declaration validates and converts the arguments; the tool's function then runs as it would
    in a run, with ``run_ctx`` as its ``RunContext`` when it takes one. Access is the caller's to
    check first. ``declare_kwargs`` go to :func:`declare_pydantic_tool`; a further hidden parameter
    named there is the caller's to supply, so bind such a tool with ``declaration.bind`` instead.
    """
    if tool.takes_ctx and run_ctx is None:
        raise TypeError(f"{tool.name}: the tool takes a RunContext, so bind it with one")
    handler = partial(tool.function, run_ctx) if tool.takes_ctx else tool.function
    return declare_pydantic_tool(tool, **declare_kwargs).bind(handler)


def _model_visible_output(function: Any) -> Any:
    """The output type to declare for ``function``'s return annotation, or ``_NOT_GIVEN`` for its own."""
    try:
        annotation = get_type_hints(function).get("return", _NOT_GIVEN)
    except Exception:  # an unresolvable hint: declare_tool reports it with the tool's name
        return _NOT_GIVEN
    unwrapped = _unwrap_tool_return(annotation)
    return _NOT_GIVEN if unwrapped is annotation else unwrapped


def _unwrap_tool_return(annotation: Any) -> Any:
    """``ToolReturn`` → ``UNSPECIFIED``, ``ToolReturn[X]`` → ``X``, applied to each union member."""
    if annotation is ToolReturn:
        return UNSPECIFIED
    origin = get_origin(annotation)
    if origin is ToolReturn:
        (value,) = get_args(annotation)
        return value
    if origin is Union or isinstance(annotation, types.UnionType):
        members = [_unwrap_tool_return(member) for member in get_args(annotation)]
        if any(member is UNSPECIFIED for member in members):
            return UNSPECIFIED
        if all(new is old for new, old in zip(members, get_args(annotation))):
            return annotation
        return Union[tuple(members)]  # noqa: UP007 — built from a runtime tuple
    return annotation
