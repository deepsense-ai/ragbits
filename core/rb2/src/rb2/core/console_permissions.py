"""Console permissions declared by extensions and carried by launcher-authenticated principals.

A terminal wildcard includes descendants, never siblings. Denies always win (ADR 0188).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from .scopes import valid_scope_id


def permission_matches(grant: str, permission: str) -> bool:
    """Whether a literal or terminal wildcard grants the requested permission."""
    return grant == permission or grant == "*" or (grant.endswith(":*") and permission.startswith(grant[:-1]))


def permits(allow: Iterable[str], deny: Iterable[str], permission: str) -> bool:
    return any(permission_matches(grant, permission) for grant in allow) and not any(
        permission_matches(grant, permission) for grant in deny
    )


@dataclass(frozen=True)
class ConsolePermission:
    """One extension-owned console action. The extension gates its routes with this same id."""

    id: str
    label: str
    help: str = ""

    def __post_init__(self) -> None:
        if (
            not valid_scope_id(self.id)
            or not self.id.startswith("admin:")
            or len(self.id.split(":")) < 3
            or "." in self.id
        ):
            raise ValueError(f"console permission {self.id!r} must be a literal admin:<extension>:<action> id")
        if not self.label.strip():
            raise ValueError("console permission label must not be blank")
