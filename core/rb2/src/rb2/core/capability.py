"""The capability seam: what an extension hands the model for one turn.

An extension that wants the model to *use* it — call its tools, read its facts — declares one
agent-space part, :attr:`~rb2.core.extension.Extension.capability`, a :class:`CapabilityProvider`
whose ``for_turn`` answers a :class:`Capability` for the turn in hand: a list of
:class:`~rb2.core.tools.ToolSpec` (rendered into the SDK's native tool by the adapter package)
and a list of :class:`ContextBlock` (rendered into prose and spliced into the system prompt or
ahead of this turn's user message). The runtime resolves every provider once per turn, after
``before_turn``, in the agent's extension order, and merges the answers into
``TurnContext.capabilities`` — the one field every adapter reads, never ``ctx.extras``, never a
catalog argument threaded through the app.

A block carries **structured** ``data`` plus a provider-owned ``render``, not bare text: a consumer
that wants the values (annotation labels → agent logic) and one that wants prose (a system-prompt
paragraph) read the same block. Within a placement, blocks keep the agent's extension order and
declare no ordering of their own; a block must not depend on another's position.

Function-path agents read the same set ambiently through :func:`current_capabilities`, a
``ContextVar`` installed around the adapter stream exactly like ``rb2.current_context()``; the
adapter packages' catalog-free ``build_tools()`` / ``build_context()`` are its renderers.

Failure keeps ``before_turn``'s rule: a provider that raises is logged and its capability
dropped — enrichment never fails the turn. A ``render`` that raises drops that one block, the same
way, at the moment it is rendered.
"""

from __future__ import annotations

import contextvars
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol

from .tools import ToolSpec

if TYPE_CHECKING:
    from rb2.db import Database

    from .adapter import TurnContext

logger = logging.getLogger("serve")

#: Where a rendered block goes: ``"system"`` joins the system prompt, ``"turn"`` rides ahead of
#: this turn's user message. Nothing finer — a block that needs a third place needs a decision.
Placement = Literal["system", "turn"]


@dataclass(frozen=True)
class ContextBlock:
    """One structured fact an extension hands the model, with the prose to say it in.

    ``kind`` is extension-qualified (``"annotations.before"``, ``"calendar.today"``) so a consumer can
    find the block it knows; ``data`` is the payload, whose shape the provider and its consumer agree
    on out of band (core cannot type it past a callable's argument); ``render`` turns that payload
    into the text an adapter splices in. Frozen: a block is a value the runtime merged, not a
    channel back to its provider.
    """

    kind: str
    data: Any
    render: Callable[[Any], str]
    placement: Placement = "system"

    def text(self) -> str:
        """The rendered prose — ``render(data)``, nothing else."""
        return self.render(self.data)


@dataclass
class Capability:
    """What the model gets this turn: tool specs plus context blocks, from one or many providers."""

    tools: list[ToolSpec] = field(default_factory=list)
    context: list[ContextBlock] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.tools or self.context)

    def block(self, kind: str) -> ContextBlock | None:
        """The first block of ``kind``, or ``None`` — how an agent function reads a block's data."""
        return next((block for block in self.context if block.kind == kind), None)

    def blocks(self, placement: Placement) -> list[ContextBlock]:
        return [block for block in self.context if block.placement == placement]

    def render(self, placement: Placement, *, separator: str = "\n\n") -> str:
        """Every block of ``placement`` rendered and joined, in the order they were merged.

        A block whose ``render`` raises is logged and skipped — a wrong renderer is a turn-time
        bug of one extension and must not take the turn down (the same rule as a provider that
        raises). Empty string when there is nothing to say, so a caller can test it.
        """
        parts: list[str] = []
        for block in self.blocks(placement):
            try:
                text = block.text()
            except Exception:
                logger.exception("context block %r failed to render — dropped from this turn", block.kind)
                continue
            if text:
                parts.append(text)
        return separator.join(parts)


class CapabilityProvider(Protocol):
    """The one method an extension's agent-space capability part implements.

    Called once per turn after every ``before_turn`` hook, with the turn context and the app's
    database. Runs in series with every other provider before the first token streams, so the same
    budget discipline as ``before_turn`` applies: an expensive provider adds latency to every turn.
    """

    async def for_turn(self, ctx: TurnContext, db: Database) -> Capability: ...


def merge_capabilities(parts: Iterable[tuple[str, Capability]]) -> Capability:
    """Fold ``(extension id, capability)`` pairs — already in the agent's extension order — into one.

    Tool names are unique across the merged set by construction when every producer qualifies
    its names (:mod:`rb2.core.tools`); a collision that slips through anyway is the later
    extension's tool dropped with an error line, never two tools the model cannot tell apart and
    never a failed turn — so the agent's roster decides the winner. Each producer's
    own boot-time ``validation_errors`` is where a collision is meant to be caught.
    """
    merged = Capability()
    claimed: dict[str, str] = {}
    for ext_id, capability in parts:
        for spec in capability.tools:
            if (owner := claimed.get(spec.name)) is not None:
                logger.error(
                    "tool name %r is claimed by both extension %r and %r — dropping the latter's",
                    spec.name,
                    owner,
                    ext_id,
                )
                continue
            claimed[spec.name] = ext_id
            merged.tools.append(spec)
        merged.context.extend(capability.context)
    return merged


# --- the ambient accessor, for agent code with no argument to receive the set through -----------

_current: contextvars.ContextVar[Capability | None] = contextvars.ContextVar("ragbits_turn_capabilities", default=None)


def set_turn_capabilities(capability: Capability) -> contextvars.Token:
    """Install the turn's capability set; pass the token to :func:`reset_turn_capabilities`. App-internal."""
    return _current.set(capability)


def reset_turn_capabilities(token: contextvars.Token) -> None:
    _current.reset(token)


def current_capabilities() -> Capability:
    """The capability set of the turn currently executing — empty outside a served turn.

    The consumer-facing accessor (exported as ``rb2.current_capabilities``): safe to call from an
    agent function body, agent tools, and anything they await or spawn. Never ``None``: an agent
    that runs standalone sees no tools and no context, not an exception.
    """
    return _current.get() or Capability()


def resolve_capability(capability: Capability | None = None) -> Capability:
    """Use the supplied capability, even when empty. Only None selects the current turn."""
    return current_capabilities() if capability is None else capability


def build_context(placement: Placement | None = None, capability: Capability | None = None) -> str:
    """Render one placement or both in system-first order for an SDK prompt."""
    source = resolve_capability(capability)
    if placement is not None:
        return source.render(placement)
    return "\n\n".join(filter(None, (source.render("system"), source.render("turn"))))
