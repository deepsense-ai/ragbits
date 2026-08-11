"""Who and where the current turn runs for, readable from anywhere inside it.

An ``init_agent`` function receives a :class:`~rb2.serve.registration.UserContext` as an
argument — but a bring-your-own-agent object never sees the serve layer at all: its tools are
plain SDK tools, and a tool that wants to know *whose conversation it is running in* (log per
user, key an external lookup by conversation, scope a cache by tenant) has no argument to find
that in. Same problem, same solution as ``artifacts.emit_artifact``: the serve app installs the
turn's identity in a ``ContextVar`` around the adapter stream, and tool code reads it ambiently::

    import rb2

    @agent.tool_plain
    def my_tool() -> str:
        who = rb2.current_context()
        return f"running for {who.user_id} in {who.conversation_id}" if who else "no turn"

``ContextVar`` rather than a global: concurrent turns each see their own value, and tasks spawned
inside a turn (a fan-out function's ``asyncio.gather``) inherit it at creation.
"""

from __future__ import annotations

import contextvars

from .registration import UserContext

_current_context: contextvars.ContextVar[UserContext | None] = contextvars.ContextVar(
    "ragbits_turn_context", default=None
)


def set_turn_context(context: UserContext) -> contextvars.Token:
    """Install the turn's identity; pass the token to :func:`reset_turn_context`. App-internal."""
    return _current_context.set(context)


def reset_turn_context(token: contextvars.Token) -> None:
    _current_context.reset(token)


def current_context() -> UserContext | None:
    """The identity of the turn currently executing, or ``None`` outside a served turn.

    The consumer-facing accessor (exported as ``rb2.serve.current_context``): safe to call
    from agent tools, ``init_agent`` function bodies, and anything they await or spawn.
    """
    return _current_context.get()
