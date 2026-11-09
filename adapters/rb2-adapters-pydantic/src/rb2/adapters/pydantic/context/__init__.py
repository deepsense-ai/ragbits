"""Context management for pydantic-ai agents served by ragbits: budget, tool-output spill, compaction (ADR 0157)."""

from .budget import ContextBudget, ContextSettings
from .cache import CacheOverflowStore, TtlCache, conversation_key
from .manager import (
    AUTO,
    HANDOFF_SUMMARY_PROMPT,
    MANUAL,
    BudgetedCompaction,
    Compaction,
    CompactionStarted,
    ContextManagement,
    ContextMeasured,
    ContextTurn,
    ConversationCompacted,
    context_agui_event,
)
from .summary import SUMMARY_PREFIX, PreparedSummary, is_summary_part, message_mark, summary_of

__all__ = [
    "AUTO",
    "HANDOFF_SUMMARY_PROMPT",
    "MANUAL",
    "SUMMARY_PREFIX",
    "BudgetedCompaction",
    "CacheOverflowStore",
    "Compaction",
    "CompactionStarted",
    "ContextBudget",
    "ContextManagement",
    "ContextMeasured",
    "ContextSettings",
    "ContextTurn",
    "ConversationCompacted",
    "PreparedSummary",
    "TtlCache",
    "context_agui_event",
    "conversation_key",
    "is_summary_part",
    "message_mark",
    "summary_of",
]
