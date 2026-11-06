"""Mapping what an identity provider says about a person's groups onto this project's roles (ADR 0237).

A *group* is the identity provider's statement — whoever administers the IdP chose its names — and
never, on its own, grounds for a decision. A *role* is this project's word, and the thing scopes hang
off (ADR 0073, ADR 0103). This module is the one deliberate bridge between them: an operator declares,
per sign-in provider, which group grants which role, and each sign-in through that provider derives
the roles its groups map to.

What it never does is touch the roles an operator assigned. The derived roles are kept beside them
(``auth/users.group_roles``), read as a union with them, and replaced wholesale by the provider's next
sign-in. An operator's record in ``permissions/account_access`` (ADR 0222) still replaces the lot —
that is the administrator override, and a sign-in never writes it.

Semantics, stated once because every caller depends on them:

- **Refresh.** Each sign-in through the provider recomputes its derived roles from the groups that
  sign-in carried, and replaces what the previous one derived.
- **Removal.** A group that is gone at the next sign-in takes its roles with it then. Between sign-ins
  derived roles lapse on their own after ``max_age`` (default a day — a session's length), so a
  removal never waits for the person to come back. An operator who needs it sooner disables the
  account.
- **Failure.** When the provider could not say what the groups are — the claim is missing, or the IdP
  sent an overage pointer instead of the list — the groups are *unknown*, which is never read as
  "unchanged". ``on_unknown="clear"`` (the default) signs the person in with no derived roles;
  ``"refuse"`` refuses the sign-in. Keeping the previous roles is not offered: it would let a removal
  hide behind an overage indefinitely.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Literal

#: Where a user factory records whether ``User.groups`` is the provider's complete answer. Absent
#: reads as complete, which is what every factory that sets ``groups`` itself always meant.
GROUPS_KNOWN_KEY = "groups_known"

OnUnknownGroups = Literal["clear", "refuse"]


@dataclass(frozen=True)
class GroupRoles:
    """What one sign-in's groups derived: the roles, or ``None`` when the groups were unknown."""

    roles: tuple[str, ...] | None

    @property
    def known(self) -> bool:
        return self.roles is not None


@dataclass(frozen=True)
class GroupRoleMapping:
    """Which identity-provider group grants which project role, for one sign-in provider.

    ``roles_by_group`` maps a group as the provider names it — an Entra group object id or app-role
    value, an OIDC ``groups`` entry — to the roles it grants. A group with no entry grants nothing, so
    an IdP administrator creating a group can never mint a role here by naming it cleverly.
    """

    roles_by_group: Mapping[str, Sequence[str]]
    on_unknown: OnUnknownGroups = "clear"
    max_age: timedelta = timedelta(hours=24)
    #: Filled in from ``roles_by_group`` — the roles this mapping can ever grant, for the boot check.
    roles: frozenset[str] = field(init=False)

    def __post_init__(self) -> None:
        if self.on_unknown not in ("clear", "refuse"):
            raise ValueError(f"GroupRoleMapping.on_unknown must be 'clear' or 'refuse', got {self.on_unknown!r}")
        if self.max_age <= timedelta(0):
            raise ValueError("GroupRoleMapping.max_age must be positive")
        roles: set[str] = set()
        for group, granted in self.roles_by_group.items():
            if not group:
                raise ValueError("GroupRoleMapping names an empty group")
            if isinstance(granted, str):
                raise TypeError(f"GroupRoleMapping[{group!r}] must be a list of roles, not the string {granted!r}")
            if any(not role for role in granted):
                raise ValueError(f"GroupRoleMapping[{group!r}] names an empty role")
            roles.update(granted)
        object.__setattr__(self, "roles", frozenset(roles))

    def derive(self, groups: Iterable[str], *, known: bool = True) -> GroupRoles:
        """The roles ``groups`` map to — sorted, deduplicated — or unknown."""
        if not known:
            return GroupRoles(None)
        derived: set[str] = set()
        for group in groups:
            derived.update(self.roles_by_group.get(group, ()))
        return GroupRoles(tuple(sorted(derived)))

    def check_vocabulary(self, declared: Iterable[str]) -> None:
        """Refuse a mapping that grants a role the project does not declare — a typo here would
        otherwise be a role nobody can see in the console and nothing ever compares."""
        undeclared = sorted(self.roles - set(declared))
        if undeclared:
            raise ValueError(f"GroupRoleMapping grants undeclared roles: {', '.join(undeclared)}")
