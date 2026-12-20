"""``rb2.adapter`` — the one SDK an agent-SDK adapter builds against.

An adapter translates one agent SDK to the turn: its events to AG-UI, its memory to and from the
record, its usage to the turn's calls. It imports ``rb2.adapter`` (and
:mod:`rb2.adapter.demo` for the demo agents it ships) and nothing else from ``ragbits``; an
adapter that also ships an extension (``ragbits_chat``) builds that half against ``rb2.ext``.
"""

from __future__ import annotations

from rb2.core.adapter import (
    AdapterCut,
    AgentAdapter,
    AppCut,
    ContextWindowExceededError,
    MemoryOutcome,
    MemoryPolicy,
    MemoryStamp,
    NoMemory,
    NoMemoryReason,
    Rewritten,
    RunFailure,
    SelfManaged,
    TurnContext,
)
from rb2.core.artifacts import (
    ArtifactSink,
    attachment_parts,
    drain_artifacts,
    emit_artifact,
    reject_attachments,
    replayed_attachment_parts,
    reset_artifact_sink,
    set_artifact_sink,
)
from rb2.core.capability import Capability, Placement, build_context, current_capabilities, resolve_capability
from rb2.core.events import (
    SubagentProgress,
    compaction_event,
    compaction_started_event,
    context_usage_event,
    flatten_tool_result,
    last_user_message,
    new_id,
    newest_user_messages,
    resume_approved,
    usage_by_model_from_calls,
    usage_event,
)
from rb2.core.extension import ExtensionRoster
from rb2.core.limits import FixedWindowLimit
from rb2.core.registration import (
    AgentFunction,
    AgentRegistration,
    AgentRunner,
    FunctionAdapter,
    UserContext,
    settings_for,
    user_context_from,
)
from rb2.core.subagents import SubagentDeclaration, SubagentDriver, SubagentOutcome, TypedSubagentDriver
from rb2.core.tool_declaration import UNSPECIFIED, ToolDeclaration, declare_tool
from rb2.core.tools import ToolSpec, tool_call_scope
from rb2.core.usage import record_llm_calls
from rb2.history.blobs import BlobStore, is_blob_ref
from rb2.history.memory_journal import journal_delta
from rb2.history.runners._common import TurnResult, error_summary, parse_data_uri, sdk_version, to_data_uri
from rb2.history.stores.claude_store import ClaudeAgentStore
from rb2.history.stores.openai_store import OpenAIAgentsStore
from rb2.history.stores.pydantic_store import PydanticAIStore
from rb2.history.tables import now_utc

__all__ = [
    "FixedWindowLimit",
    "now_utc",
    "AdapterCut",
    "AgentAdapter",
    "AgentFunction",
    "AgentRegistration",
    "AgentRunner",
    "UserContext",
    "AppCut",
    "ArtifactSink",
    "BlobStore",
    "Capability",
    "ClaudeAgentStore",
    "ContextWindowExceededError",
    "ExtensionRoster",
    "FunctionAdapter",
    "MemoryOutcome",
    "MemoryPolicy",
    "MemoryStamp",
    "NoMemory",
    "NoMemoryReason",
    "OpenAIAgentsStore",
    "Placement",
    "PydanticAIStore",
    "Rewritten",
    "RunFailure",
    "SelfManaged",
    "SubagentDeclaration",
    "SubagentDriver",
    "SubagentOutcome",
    "SubagentProgress",
    "TypedSubagentDriver",
    "ToolDeclaration",
    "ToolSpec",
    "TurnContext",
    "TurnResult",
    "UNSPECIFIED",
    "attachment_parts",
    "compaction_event",
    "compaction_started_event",
    "context_usage_event",
    "build_context",
    "current_capabilities",
    "declare_tool",
    "drain_artifacts",
    "emit_artifact",
    "error_summary",
    "flatten_tool_result",
    "is_blob_ref",
    "journal_delta",
    "last_user_message",
    "new_id",
    "newest_user_messages",
    "parse_data_uri",
    "record_llm_calls",
    "reject_attachments",
    "replayed_attachment_parts",
    "reset_artifact_sink",
    "resolve_capability",
    "resume_approved",
    "sdk_version",
    "set_artifact_sink",
    "settings_for",
    "to_data_uri",
    "tool_call_scope",
    "usage_by_model_from_calls",
    "usage_event",
    "user_context_from",
]
