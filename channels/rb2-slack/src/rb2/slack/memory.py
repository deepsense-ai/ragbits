"""The channel's soft edge to rb2-memory: asking before a Slack turn's memories are kept (ADR 0179).

rb2-memory runs on every channel's turns; on a channel its policy *proposes on* (Slack, by
default) it stores nothing after the turn and emits ``memory.proposed`` instead, because Slack has
no memory panel to undo a write in. The renderer reads that event off the turn's stream, the channel
keeps the candidates under an opaque token (``slack/pending``) and asks the asker alone —
*Remember this* / *No thanks* — and an accepted proposal is stored through
``Memory.accept_proposal`` (the memory extension's state), validated against the corpus as it
stands then. A channel without
rb2-memory never sees the event, and on one whose policy stores directly the ``memory.saved``
events become a notice instead.

Feature-detected through ``runtime.extensions`` and reached through the extension object's
``accept_proposal`` — never imported: rb2-memory brings the web channel's surface with it, which
this channel's import contract keeps out. A server without it simply never proposes.
"""

from __future__ import annotations

import logging
from typing import Any

from rb2.ext.channel import AgentRuntime

from .store import EXTENSION_ID, Pending

logger = logging.getLogger("serve")

MEMORY_EXTENSION = "memory"
#: The CUSTOM events rb2-memory emits after a turn (``rb2.memory.hooks``) — wire vocabulary,
#: spelled here so the channel needs no import to read them.
PROPOSED_EVENT = "memory.proposed"
SAVED_EVENT = "memory.saved"


async def accept(runtime: AgentRuntime, pending: Pending) -> list[str] | None:
    """Store the memories ``pending`` proposed; what landed, by content — or ``None`` when memory is
    not there to store them (uninstalled, off, switched off by its flag)."""
    # The feature object is the memory extension's state (ADR 0256): present only while it runs, on.
    extension: Any = _memory_feature(runtime)
    accept_proposal = getattr(extension, "accept_proposal", None)
    if not callable(accept_proposal) or not getattr(extension, "enabled", False):
        return None
    if not await runtime.feature_enabled(MEMORY_EXTENSION):
        return None
    return await accept_proposal(
        runtime.db,
        tenant_id=pending.tenant_id,
        user_id=pending.user_id,
        conversation_id=pending.conversation_id,
        user_text=pending.user_text,
        channel_id=EXTENSION_ID,
        candidates=list(pending.data.get("candidates", [])),
    )


__all__ = ["PROPOSED_EVENT", "SAVED_EVENT", "accept"]


def _memory_feature(runtime: Any) -> Any:
    """The memory feature object: the extension's state while the server runs (ADR 0256), else the
    configured object the extension was produced from (ADR 0257)."""
    state = runtime.extension_state(MEMORY_EXTENSION)
    if state is not None:
        return state
    return getattr(runtime.extensions.get(MEMORY_EXTENSION), "source", None)
