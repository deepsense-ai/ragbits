"""Microsoft Entra ID (Microsoft 365) as a sign-in provider, for one organisation's tenant (ADR 0237).

Entra is an OpenID Connect issuer, so most of it is the generic path: the launcher discovers the
tenant's endpoints, verifies the ID token and calls the login hook (ADR 0144). What this module adds
is the part Entra answers differently from the OIDC default, each of which would otherwise make a
working configuration fail or, worse, quietly mean something else:

- **The subject is ``oid``, not ``sub``.** Entra's ``sub`` is *pairwise*: the same person has a
  different ``sub`` under every app registration, so re-registering the application would make every
  identity a stranger. ``oid`` is the person's object id in the tenant, stable across registrations.
  The launcher is told to read it (``subject_claim = "oid"``), and the factory prefers it.
- **There is no ``email_verified``.** Entra emits ``email`` only as a configured optional claim and
  never says it is verified, so the generic rule would refuse every sign-in. An address in one of the
  operator's ``verified_domains`` — domains the tenant's administrator controls — counts as verified,
  as does Entra's own ``xms_edov`` (email domain owner verified) claim.
- **Groups come as a list, or as an overage pointer.** Past a couple of hundred groups the token
  carries ``_claim_names`` instead of ``groups``. That is *unknown*, never "no groups", and the
  :class:`~rb2.auth.groups.GroupRoleMapping` failure rule decides what happens. App roles
  (``roles``) have no overage and are the recommended claim to map: an Entra administrator assigns a
  group to an app role once, and the token carries the role.
- **One tenant.** ``common`` / ``organizations`` / ``consumers`` name no issuer — the token's ``iss``
  varies with whoever signs in — and an issuer that varies cannot be pinned. A multi-tenant
  deployment is a decision this helper does not take.

Nothing here talks to Microsoft Graph: what a sign-in knows is what the verified token says.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Literal

from .credentials import normalize_email
from .groups import GROUPS_KNOWN_KEY, GroupRoleMapping
from .launcher_provider import LauncherSignInProvider
from .oidc import issuer_tenant_key
from .providers import OAuth2Provider, claim_is_true
from .types import SignInRefused, TUser, User

#: Entra's sign-in authority.
ENTRA_AUTHORITY = "https://login.microsoftonline.com"

#: The authority segments that name no single tenant, refused because their issuer is not fixed.
_MULTI_TENANT = frozenset({"common", "organizations", "consumers"})

#: Which claim carries what is mapped to roles: app roles (recommended) or group object ids.
GroupClaim = Literal["roles", "groups"]

#: What the launcher must forward to the login hook for :func:`entra_user_factory` to see it.
FORWARDED_CLAIMS: tuple[str, ...] = ("tid", "oid", "roles", "groups", "_claim_names", "xms_edov", "acct")

#: Entra's optional ``acct`` claim: ``1`` is a guest (B2B) in the tenant, whose ``email`` is their home
#: organisation's statement, not one the tenant's domains vouch for.
GUEST_ACCOUNT = 1


def entra_tenant(tenant_id: str) -> str:
    """``tenant_id`` checked and normalized: a directory (tenant) id, which is a GUID."""
    if not tenant_id or tenant_id.lower() in _MULTI_TENANT:
        raise ValueError(
            "Entra sign-in needs one tenant's directory id; 'common', 'organizations' and 'consumers' "
            "name no single issuer, so the identities they sign in could not be pinned to one"
        )
    try:
        return str(uuid.UUID(tenant_id))
    except ValueError as exc:
        raise ValueError(f"Entra tenant id must be the directory (tenant) id, a GUID; got {tenant_id!r}") from exc


def entra_issuer(tenant_id: str) -> str:
    """The v2.0 issuer of one tenant — what ``iss`` says and what the launcher's ``issuer`` names."""
    return f"{ENTRA_AUTHORITY}/{entra_tenant(tenant_id)}/v2.0"


def _verified(claims: dict[str, Any], email: str, verified_domains: frozenset[str]) -> bool:
    if str(claims.get("acct", "")).strip() == str(GUEST_ACCOUNT):
        # A guest's address is in whatever domain their home organisation says; the tenant's own
        # domains vouch only for its members.
        return False
    if claim_is_true(claims.get("email_verified")) or claim_is_true(claims.get("xms_edov")):
        return True
    domain = email.rsplit("@", 1)[-1].lower() if "@" in email else ""
    return bool(domain) and domain in verified_domains


def _groups(claims: dict[str, Any], group_claim: GroupClaim) -> tuple[list[str], bool]:
    """The mapped claim's values, and whether they are the complete answer."""
    value = claims.get(group_claim)
    if group_claim == "groups":
        overage = group_claim in (claims.get("_claim_names") or {}) or claim_is_true(claims.get("hasgroups"))
        if overage or not isinstance(value, list):
            return [], False
        return [str(group) for group in value], True
    # Entra leaves `roles` out when nothing is assigned, so absence is "none", not "unknown".
    if value is None:
        return [], True
    if not isinstance(value, list):
        return [], False
    return [str(role) for role in value], True


def entra_user_factory(
    name: str,
    *,
    tenant_id: str,
    group_claim: GroupClaim = "roles",
    verified_domains: Sequence[str] = (),
) -> Callable[[dict[str, Any]], User]:
    """A ``user_factory`` for one Entra tenant's verified claims.

    Refuses a token from another tenant (``tid``, or ``iss`` when ``tid`` was not forwarded) — the
    issuer check upstream already should, and this is the second gate. The subject is ``oid`` when
    present. ``User.groups`` carries the ``group_claim`` values, with ``metadata["groups_known"]``
    saying whether they are complete (ADR 0237).
    """
    tenant = entra_tenant(tenant_id)
    issuer = entra_issuer(tenant)
    domains = frozenset(domain.strip().lower() for domain in verified_domains if domain.strip())

    def factory(claims: dict[str, Any]) -> User:
        tid = claims.get("tid")
        foreign_tid = tid is not None and str(tid).lower() != tenant
        # Without `tid` the issuer has to say which tenant; a token that names neither is refused.
        foreign_iss = tid is None and claims.get("iss") != issuer
        if foreign_tid or foreign_iss:
            raise SignInRefused("That Microsoft account belongs to a different organisation.", status_code=403)
        subject = claims.get("oid") or claims.get("sub")
        if not subject:
            raise ValueError(f"the {name} id token carries neither 'oid' nor 'sub'")
        email = claims.get("email")
        if not email:
            raise ValueError(
                f"the {name} id token carries no 'email' claim for subject {subject}; add the optional "
                f"'email' claim to the app registration's ID token"
            )
        groups, known = _groups(claims, group_claim)
        return User(
            user_id=normalize_email(str(email)),
            subject=str(subject),
            username=str(email).split("@")[0],
            email=str(email),
            full_name=str(claims["name"]) if claims.get("name") else None,
            groups=groups,
            metadata={
                "provider": name,
                "verified_email": _verified(claims, str(email), domains),
                GROUPS_KNOWN_KEY: known,
                "entra_tenant_id": tenant,
            },
        )

    return factory


def entra_id_provider(
    *,
    tenant_id: str,
    name: str = "microsoft",
    display_name: str = "Microsoft",
    group_claim: GroupClaim = "roles",
    group_roles: GroupRoleMapping | None = None,
    verified_domains: Sequence[str] = (),
    tenant_from: Callable[[User], str] | None = None,
    user_factory: Callable[[dict[str, Any]], TUser | Awaitable[TUser]] | None = None,
    session_expiry_hours: int = 24,
) -> LauncherSignInProvider[Any]:
    """One Entra tenant as a launcher-verified sign-in provider (ADR 0144), ready for ``auth(...)``.

    ``name`` must match the launcher's provider entry. ``group_roles`` maps app roles (or group ids,
    with ``group_claim="groups"``) to this project's roles; without it, a sign-in derives none.
    ``tenant_from`` defaults to one application tenant for everyone the Entra tenant signs in, named
    after the provider. ``user_factory`` replaces the Entra factory outright — an application that
    does keeps the tenant check, the subject and the group completeness rule its own business.
    """
    tenant = entra_tenant(tenant_id)
    base = f"{ENTRA_AUTHORITY}/{tenant}"
    provider: OAuth2Provider[Any] = OAuth2Provider(
        name=name,
        display_name=display_name,
        authorize_url=f"{base}/oauth2/v2.0/authorize",
        token_url=f"{base}/oauth2/v2.0/token",
        scopes=["openid", "email", "profile"],
        user_factory=user_factory
        or entra_user_factory(name, tenant_id=tenant, group_claim=group_claim, verified_domains=verified_domains),
        issuers=(entra_issuer(tenant),),
        jwks_url=f"{base}/discovery/v2.0/keys",
        tenant_from=tenant_from or issuer_tenant_key(name),
        end_session_url=f"{base}/oauth2/v2.0/logout",
        group_roles=group_roles,
    )
    return LauncherSignInProvider(provider, session_expiry_hours=session_expiry_hours)
