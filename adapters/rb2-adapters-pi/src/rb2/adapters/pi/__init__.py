"""Pi coding agent adapter for the ragbits AG-UI serving layer.

Installed as its own distribution (``rb2-adapters-pi``) so the core serving layer never knows
about Pi; ``rb2.core.registration`` resolves this module for ``framework="pi"``. Pi is driven as
a subprocess (``pi --mode rpc``), so the distribution has no SDK dependency — only the ``pi`` CLI on
``PATH``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .adapter import PiAgentAdapter, PiTurnError
from .connected_tools import ToolBridge, build_context, build_tools, tool_manifest
from .mapper import PiAguiMapper
from .rpc import PiProcess, PiProcessError

if TYPE_CHECKING:
    from rb2.adapter import AgentRegistration


def build_adapter(registration: AgentRegistration):
    """``app.agent``-style function registration is not implemented for Pi.

    Pi runs its own agent loop in its own process — there is no agent object for a function to drive
    — so serve ``PiAgentAdapter`` directly via ``app.add_adapter(adapter)`` instead.
    """
    raise NotImplementedError(
        f"agent {registration.name!r}: framework='pi' does not support app.agent; "
        "use PiAgentAdapter with app.add_adapter(adapter)"
    )


__all__ = [
    "PiAgentAdapter",
    "PiAguiMapper",
    "PiProcess",
    "PiProcessError",
    "PiTurnError",
    "ToolBridge",
    "build_adapter",
    "build_context",
    "build_tools",
    "tool_manifest",
]
