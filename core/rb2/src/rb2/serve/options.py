"""Serving options shared by ``RagbitsApp.run()`` and ``RagbitsApp.fastapi()``.

A :class:`ServeOptions` holds the server settings that are not declarations on the app: what a
conversation erasure does to usage rows, the CORS allowlist, and how turns are persisted. Every
field defaults to ``None``, which means *not set*: the server's own default applies, so a
default that changes later reaches callers who never set the field.

Precedence, highest first: a direct keyword argument to ``fastapi()``, the field on the
``options`` object, the server default. A direct keyword left at ``None`` (its default) does not
override the option.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields
from typing import TYPE_CHECKING, Any, Literal

from rb2.history.retention import ERASE_USAGE_MODES

if TYPE_CHECKING:
    from rb2.core.persistence import PersistencePolicy
    from rb2.history.memory_journal import PayloadCipher

__all__ = ["ServeOptions"]


@dataclass(frozen=True, kw_only=True)
class ServeOptions:
    """Typed server settings for ``app.run(options=...)`` and ``app.fastapi(options=...)``.

        app.run(options=rb2.ServeOptions(erase_usage="delete"))

    Each field left at ``None`` keeps the server default:

    - ``erase_usage``: ``"tombstone"`` (the default) anonymises a deleted conversation's usage
      rows and keeps cost totals; ``"delete"`` removes them.
    - ``cors_origins``: the origins allowed to make credentialed cross-origin requests. ``None``
      reads ``AGUI_ALLOWED_ORIGINS``; an empty sequence allows none.
    - ``persistence_policy``: prepares each turn's buffered content before it is written.
    - ``defer_title``: whether the first-turn title is written with the final turn instead of on
      first contact.
    - ``memory_cipher``: encrypts memory-journal payloads at rest.

    Invalid values raise at construction: ``ValueError`` for an unknown ``erase_usage`` and
    ``TypeError`` for a wrongly shaped value.
    """

    erase_usage: Literal["tombstone", "delete"] | None = None
    cors_origins: Sequence[str] | None = None
    persistence_policy: PersistencePolicy | None = None
    defer_title: bool | None = None
    memory_cipher: PayloadCipher | None = None

    def __post_init__(self) -> None:
        if self.erase_usage is not None and self.erase_usage not in ERASE_USAGE_MODES:
            raise ValueError(f"erase_usage must be one of {ERASE_USAGE_MODES}, got {self.erase_usage!r}")
        if self.cors_origins is not None:
            # A bare string is a sequence of characters, never a list of origins.
            if isinstance(self.cors_origins, str) or not isinstance(self.cors_origins, Sequence):
                raise TypeError("cors_origins must be a sequence of origins")
            origins = tuple(self.cors_origins)
            if not all(isinstance(origin, str) for origin in origins):
                raise TypeError("cors_origins must contain only strings")
            # Frozen: a caller's list mutated later cannot change these options.
            object.__setattr__(self, "cors_origins", origins)
        if self.defer_title is not None and not isinstance(self.defer_title, bool):
            raise TypeError(f"defer_title must be a bool or None, got {type(self.defer_title).__name__}")


def resolve_serve_options(options: ServeOptions | None, direct: Mapping[str, Any]) -> dict[str, Any]:
    """The settings to hand the server: only those that were set, direct keywords first.

    ``direct`` maps option names to the values passed directly to ``fastapi()``; ``None`` there
    means omitted. A name absent from the result keeps the server's own default.
    """
    if options is not None and not isinstance(options, ServeOptions):
        raise TypeError(f"options must be a rb2.ServeOptions, got {type(options).__name__}")
    names = {field.name for field in fields(ServeOptions)}
    unknown = set(direct) - names
    if unknown:
        raise TypeError(f"not a serve option: {', '.join(sorted(unknown))}")
    resolved: dict[str, Any] = {}
    for name in sorted(names):
        value = direct.get(name)
        if value is None and options is not None:
            value = getattr(options, name)
        if value is not None:
            resolved[name] = value
    return resolved
