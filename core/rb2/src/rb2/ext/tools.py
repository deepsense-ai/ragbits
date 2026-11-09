"""Declaring, describing and binding tools (ADR 0255; ADR 0241, ADR 0242, ADR 0243)."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from rb2.core.context import current_context
from rb2.core.registration import UserContext, user_context_from
from rb2.core.tool_declaration import UNSPECIFIED, ToolDeclaration, declare_tool
from rb2.core.tools import (
    ToolDescriptor,
    ToolSpec,
    UnsupportedAnnotation,
    annotate_tool,
    bind,
    describe_tools,
    guarded,
    validation_errors,
)
from rb2.core.turn_events import emit_event

if TYPE_CHECKING:
    from rb2.serve.tool_console import DeclaredToolCatalog as DeclaredToolCatalog


def __getattr__(name: str) -> Any:
    # Lazy, so a channel that declares tools does not import the HTTP layer the console lives in.
    if name == "DeclaredToolCatalog":
        return importlib.import_module("rb2.serve.tool_console").DeclaredToolCatalog
    raise AttributeError(f"module 'rb2.ext.tools' has no attribute {name!r}")


__all__ = [
    "UNSPECIFIED",
    "DeclaredToolCatalog",
    "ToolDeclaration",
    "ToolDescriptor",
    "ToolSpec",
    "UnsupportedAnnotation",
    "UserContext",
    "annotate_tool",
    "bind",
    "current_context",
    "declare_tool",
    "describe_tools",
    "emit_event",
    "guarded",
    "user_context_from",
    "validation_errors",
]
