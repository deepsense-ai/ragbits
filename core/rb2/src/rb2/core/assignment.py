"""The agent-assignment seam: which agent a new conversation is pinned to (ADR 0268).

Core picks a conversation's agent once, at first contact — ``forwardedProps.agent`` when the request
names one, else the default — and pins it: agent memory is not portable across SDKs, so a later turn
can never move the conversation. :class:`AgentAssignment` is the one place an extension may change
that first choice, for example to split a base agent's new conversations across variant agents in an
experiment (``rb2-experiments``).

**Single slot, not a chain**, for the reason :func:`~rb2.core.access.resolve_access` gives: two
assigners would have to be composed in *some* order, and the alphabetical id order the rest of the
extension system uses is the wrong tiebreak for "which experiment owns this user". Two contributors
is a boot error naming both.

**First contact only, and advisory.** The assigner is asked only when a conversation has no row yet
and no channel bound the adapter itself. It answers a registered agent name or ``None`` (keep the
request's choice). An unregistered answer, an exception or an answer later than
:data:`ASSIGNMENT_TIMEOUT` keeps the request's choice and is logged: assignment never fails a turn.
Unlike the other :class:`~rb2.core.extension.Policy` slots it follows its extension's feature flag:
an operator switching the extension off stops new assignments, which is what turning an experiment
off means.

**Async, and outside every transaction.** It runs on the loop before the conversation is registered,
with no write view open, so an assigner may read and write its own namespace with
``Database.aread`` / ``Database.awrite``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from rb2.db import Database

    from .extension import Extension
    from .principal import Principal

#: Seconds an assigner may take before the request's own choice is used.
ASSIGNMENT_TIMEOUT = 5.0


@dataclass(frozen=True)
class AgentRequest:
    """What an assigner is asked about: a new conversation and the agent it would get otherwise."""

    principal: Principal
    tenant_id: str
    conversation_id: str
    #: The registered agent the request resolved to — named by the request, or the default.
    requested: str
    #: Whether the request named ``requested`` itself (``forwardedProps.agent``).
    explicit: bool
    #: Every registered agent name, in registration order.
    agents: tuple[str, ...]
    #: The channel that admitted the turn.
    channel_id: str


@runtime_checkable
class AgentAssignment(Protocol):
    """Answers which registered agent a new conversation is pinned to, or ``None`` to keep
    :attr:`AgentRequest.requested`."""

    async def assign(self, db: Database, request: AgentRequest) -> str | None: ...


def resolve_agent_assignment(extensions: Mapping[str, Extension]) -> tuple[str, AgentAssignment] | None:
    """The one assigner among these extensions with its extension id, or ``None``."""
    contributors: list[tuple[str, Callable[[], AgentAssignment]]] = []
    for ext in extensions.values():
        if (factory := ext.agent_assignment) is not None:
            contributors.append((ext.id, factory))
    if not contributors:
        return None
    if len(contributors) > 1:
        names = ", ".join(sorted(ext_id for ext_id, _ in contributors))
        raise ValueError(
            f"extensions {names} both contribute an agent assignment, and which one pins a new "
            "conversation's agent must not depend on id order — install only one, or disable the others."
        )
    ext_id, factory = contributors[0]
    return ext_id, factory()
