"""Per-application sharing capabilities, configured before serving (ADR 0098)."""

from __future__ import annotations

from dataclasses import dataclass

from .adapters import ShareNotifier, UserSuggester


@dataclass
class SharingOptions:
    """What ``shares(...)`` was handed: the one boolean capability and the two application seams.

    ``org_links`` gates the organization-wide link everywhere it is consulted. ``suggest_users`` is
    the address-book search behind ``GET /api/users/suggest`` (``None`` — the route answers an empty
    list and ``features.shares.user_suggest`` is ``false``, so the dialog offers a plain email
    field). ``notify`` is told after every grant or parked invite (``None`` — nobody is told).
    """

    org_links: bool = True
    suggest_users: UserSuggester | None = None
    notify: ShareNotifier | None = None
    recipient_domains: tuple[str, ...] | None = None

    @property
    def user_suggest(self) -> bool:
        return self.suggest_users is not None
