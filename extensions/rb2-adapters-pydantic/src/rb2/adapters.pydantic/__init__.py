"""Pydantic AI adapter for the ragbits AG-UI serving layer.

Installed as its own distribution (``rb2-adapters-pydantic``) so the core serving layer never
imports the SDK; ``rb2.core.registration`` resolves this module for ``framework="pydantic_ai"``.
"""

from .adapter import (
    PydanticAgentAdapter,
    PydanticFunctionAdapter,
    build_adapter,
    build_pydantic_adapter,
)
from .connected_tools import build_context, build_tools
from .recording import RecordingModel, llm_call_rows

__all__ = [
    "PydanticAgentAdapter",
    "PydanticFunctionAdapter",
    "RecordingModel",
    "build_adapter",
    "build_context",
    "build_tools",
    "llm_call_rows",
    "build_pydantic_adapter",
]
