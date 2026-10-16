"""After-reply producers: events a turn adds once its reply is complete, beside its commit.

The epilogue (``rb2.core.epilogue``) speaks after the turn has *committed*; an after-reply producer
speaks as soon as the *reply* is complete. The runtime starts every app-registered producer
(``RagbitsApp.set_after_reply``) the moment the adapter's run ends cleanly, concurrently with the turn's
persistence policy, persist and after-commit hooks, and appends the AG-UI events they return to the
still-open response stream (ADR 0164). Suggested replies are the shipped use: they read the reply and
the question, nothing the commit produces, so waiting for the commit would only delay them.

They are the one part of a turn that nobody has to wait for. A consumer that leaves after the reply
(the writer sent their next message, closed the tab) stops them, and so does the conversation's next
turn being admitted — the writer has moved on and the suggestions are moot. Each is best-effort: one
that raises is logged and skipped. All of them together share the epilogue's wall-clock budget. Their
events are live-only, like the epilogue's: nothing they emit is stored or replayed.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from ag_ui.core import BaseEvent


@dataclass(frozen=True)
class AfterReply:
    """The completed reply handed to each after-reply producer. The turn is not committed yet, so
    there is no turn index; ``assistant_text`` is the reply's text as streamed. ``extras`` is a
    read-only view of the turn's ``TurnContext.extras``, where the application's own turn function
    may leave what its producer needs (the tools it used, the language it answered in)."""

    tenant_id: str
    conversation_id: str
    user_text: str | None
    assistant_text: str
    extras: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))


#: An after-reply producer: given the completed reply, return AG-UI events to append to the stream
#: (or ``None``/``[]`` for nothing). Async so it runs on the loop and can be cancelled.
AfterReplyProducer = Callable[[AfterReply], Awaitable[list[BaseEvent] | None]]
