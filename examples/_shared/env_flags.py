"""Boolean switches from the environment, read strictly — shared by the examples' main files."""

from __future__ import annotations

import os

_ON = frozenset({"1", "true", "yes", "on"})
_OFF = frozenset({"", "0", "false", "no", "off"})


def env_flag(name: str) -> bool:
    """A boolean switch from the environment, read strictly: unset or empty is off, ``1``/``true``/
    ``yes``/``on`` is on, ``0``/``false``/``no``/``off`` is off (any case), and anything else is a boot
    error naming the variable — a typo never switches a policy on, or silently leaves it off."""
    raw = (os.environ.get(name) or "").strip().lower()
    if raw in _OFF:
        return False
    if raw in _ON:
        return True
    raise ValueError(f"{name} must be one of 1/true/yes/on or 0/false/no/off, got {os.environ.get(name)!r}")
