"""Per-application sharing capabilities, configured before serving (ADR 0098)."""

from __future__ import annotations

from dataclasses import dataclass

from .adapters import ShareNotifier, UserSuggester


@dataclass
class SharingOptions:
    """What ``shares(...)`` was handed: the two boolean capabilities and the two application seams.

    ``org_links`` gates the organization-wide link everywhere it is consulted. ``allow_reply_grants``
    is whether a recipient may continue a shared conversation at all — off (the default), every
    non-owner is capped at ``read`` wherever access is decided and ``write`` is refused on the
    share routes. ``suggest_users`` is
    the address-book search behind ``GET /api/conversations/share-suggestions`` (``None`` — the route answers an empty
    list and ``features.shares.user_suggest`` is ``false``, so the dialog offers a plain email
    field). ``notify`` is told after every grant or parked invite the owner asked to announce
    (``None`` — nobody is told). ``recipient_note`` is the dialog's line on what a recipient sees.
    """

    org_links: bool = True
    allow_reply_grants: bool = False
    suggest_users: UserSuggester | None = None
    notify: ShareNotifier | None = None
    recipient_domains: tuple[str, ...] | None = None
    recipient_note: str | None = None

    @property
    def user_suggest(self) -> bool:
        return self.suggest_users is not None
