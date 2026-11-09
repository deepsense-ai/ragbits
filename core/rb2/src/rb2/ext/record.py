"""The record an extension may read (ADR 0255): core's tables, the event-log helpers, the access
vocabulary and the erase report types. Extension code reads every module's tables and writes only
its own namespace; core never reads an extension's (ADR 0014)."""

from __future__ import annotations

from rb2.core.events import (
    TOOL_DISPLAY_EVENT,
    USER_MESSAGE_EVENT,
    assistant_text_from_events,
    read_turn,
    user_messages_from_log,
    user_messages_from_run_input,
)
from rb2.core.schemas import installed_schemas
from rb2.core.store import AguiStore, Permission, highest, owned_by, parse_permission, redacted_events
from rb2.history.retention import DependentConversation, Erased
from rb2.history.tables import (
    AGUI_EVENTS,
    BLOB_REFS,
    CONVERSATION_BLOBS,
    CONVERSATIONS,
    CONVERSATIONS_BY_UPDATED,
    CORE,
    CORE_SCHEMA,
    LLM_CALLS,
    TURNS,
    now_utc,
    to_us,
)

__all__ = [
    "AGUI_EVENTS",
    "BLOB_REFS",
    "CONVERSATIONS",
    "CONVERSATIONS_BY_UPDATED",
    "CONVERSATION_BLOBS",
    "CORE",
    "CORE_SCHEMA",
    "LLM_CALLS",
    "TOOL_DISPLAY_EVENT",
    "TURNS",
    "USER_MESSAGE_EVENT",
    "AguiStore",
    "DependentConversation",
    "Erased",
    "Permission",
    "assistant_text_from_events",
    "highest",
    "installed_schemas",
    "now_utc",
    "owned_by",
    "parse_permission",
    "read_turn",
    "redacted_events",
    "to_us",
    "user_messages_from_log",
    "user_messages_from_run_input",
]
