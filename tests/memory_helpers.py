"""Shared readers for a turn's ``MemoryOutcome`` in tests."""

from __future__ import annotations


def memory_full(ctx) -> bytes | None:
    """The turn's complete final memory state, whatever ``MemoryOutcome`` variant carried it.

    ``AppCut``/``AdapterCut``/``Rewritten`` all carry ``full``; ``SelfManaged``/``NoMemory`` and an
    unset outcome carry none. Tests that only care about memory *content* read through this; tests
    that care about *how* it is journalled assert on the variant instead.
    """
    return getattr(ctx.memory_outcome, "full", None)
