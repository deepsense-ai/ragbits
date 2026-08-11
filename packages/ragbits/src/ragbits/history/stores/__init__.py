"""Persistence layer: one shared ``HistoryStore`` + per-SDK codecs.

Every SDK writes to the same ``messages`` / ``turns`` tables; each per-SDK module contributes a codec
(pure function: native dict → common slice + extras) and a thin, SDK-named store class. Stores are
PURE storage code — they import NO agent SDK, so they are fast to import and testable without any
network / API keys; the SDK-specific serialization lives in the runners.
"""

from __future__ import annotations

from .base import HistoryStore
from .claude_store import ClaudeAgentStore
from .openai_store import OpenAIAgentsStore
from .pydantic_store import PydanticAIStore

__all__ = ["HistoryStore", "ClaudeAgentStore", "OpenAIAgentsStore", "PydanticAIStore"]
