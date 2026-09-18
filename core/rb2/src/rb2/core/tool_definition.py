"""Explicit, inspectable callable definitions for application-owned tools.

Description needs only a function or unbound method. Binding happens after the application
has resolved dependencies and access. No SDK types or application policy live here.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, get_type_hints

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, create_model

from .tools import ToolDescriptor, ToolSpec, _arg_docs, guarded, screened


@dataclass(frozen=True)
class ToolDefinition(ToolDescriptor):
    """A typed callable's contract, independent of its clients and runtime context.

    ``output_schema`` describes successful Python return values, before an adapter's
    serialization. Guarded failures return text. An explicit ``output_type`` can describe
    the model-visible value when a handler returns an SDK-specific result envelope.
    """

    input_model: type[BaseModel]

    @classmethod
    def from_callable(
        cls,
        handler: Callable[..., Any],
        *,
        name: str,
        description: str | None = None,
        hidden_parameters: frozenset[str] = frozenset(),
        output_type: Any = inspect.Signature.empty,
    ) -> ToolDefinition:
        """Describe a callable without invoking it or constructing its owner.

        Hidden parameters must be supplied by the application when binding; they never
        become model arguments. Unbound ``self`` is automatically hidden. Variadic and
        positional-only public arguments are rejected because invocation uses a JSON object.
        """
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name):
            raise ValueError(f"Invalid tool name: {name!r}")
        signature = inspect.signature(handler)
        unknown = hidden_parameters - signature.parameters.keys()
        if unknown:
            raise ValueError(f"{name}: unknown hidden parameters: {sorted(unknown)}")
        hints = get_type_hints(handler, include_extras=True)
        doc = inspect.getdoc(handler) or ""
        docs = _arg_docs(doc)
        fields: dict[str, Any] = {}
        for key, parameter in signature.parameters.items():
            if key == "self" or key in hidden_parameters:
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
        result_type = (
            hints.get("return", inspect.Signature.empty) if output_type is inspect.Signature.empty else output_type
        )
        if result_type is inspect.Signature.empty:
            raise TypeError(f"{name}: a return annotation or output_type is required")
        return cls(
            name=name,
            method_name=handler.__name__,
            description=description if description is not None else doc.split("\n\n", 1)[0],
            parameters=model.model_json_schema(),
            output_schema=TypeAdapter(result_type).json_schema(mode="serialization"),
            input_model=model,
        )

    def bind(self, handler: Callable[..., Any]) -> ToolSpec:
        """Bind a dependency/context-bound handler with argument validation and core guards.

        Arguments are validated and converted to their declared Python types (including
        nested models). Return objects are preserved, including application result metadata.
        Sync functions run in a worker thread. Cancellation of async functions propagates.
        """

        @functools.wraps(handler)
        async def invoke(**arguments: Any) -> Any:
            values = self.input_model.model_validate(arguments)
            kwargs = {key: getattr(values, key) for key in type(values).model_fields}
            if inspect.iscoroutinefunction(handler):
                return await handler(**kwargs)
            result = await asyncio.to_thread(handler, **kwargs)
            return await result if inspect.isawaitable(result) else result

        raw = screened(invoke, tool_name=self.name)
        return ToolSpec(
            name=self.name,
            method_name=self.method_name,
            description=self.description,
            parameters=self.parameters,
            output_schema=self.output_schema,
            handler=guarded(raw, tool_name=self.name),
            raw_handler=raw,
        )
