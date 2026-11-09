"""What an extension reads off, or records against, one turn (ADR 0255)."""

from __future__ import annotations

from rb2.core.adapter import TurnContext
from rb2.core.redaction import PLACEHOLDER, redact_text
from rb2.core.registration import SETTINGS_EXTRA_KEY, settings_for, user_settings
from rb2.core.turn_events import emit_event
from rb2.core.usage import bind_llm_call_sink, record_llm_calls, reset_llm_call_sink
from rb2.history.pricing import price_calls

__all__ = [
    "PLACEHOLDER",
    "SETTINGS_EXTRA_KEY",
    "TurnContext",
    "bind_llm_call_sink",
    "emit_event",
    "price_calls",
    "record_llm_calls",
    "redact_text",
    "reset_llm_call_sink",
    "settings_for",
    "user_settings",
]
