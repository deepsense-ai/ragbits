"""The HTTP end of the identity seam: the dependency every protected route resolves its caller
through, plus the seam's names re-exported for the extensions and routes that need them.

The seam itself is :mod:`rb2.core.identity` — framework-free, as everything under ``rb2.core``
is. What lives here is the one piece that cannot be: :func:`get_principal` raises
``HTTPException``, which is FastAPI's. An extension contributing identity, or a route depending on
it, imports from *this* module and gets both halves in one place.
"""

from __future__ import annotations

from fastapi import HTTPException, Request

from rb2.core.identity import (
    Absent,
    DirectoryUser,
    IdentityContribution,
    IdentityOutcome,
    IdentityProvider,
    LinkedIdentities,
    LinkRefused,
    NoAuthProvider,
    Principal,
    Rejected,
    Resolved,
    UserDirectory,
    dev_principal,
    linked_identities,
    no_auth_enabled,
    no_auth_installed,
    resolve_linked_identity,
    sign_in_description,
    user_directory,
)
from rb2.core.scopes import apply_account_authority

__all__ = [
    "Absent",
    "DirectoryUser",
    "IdentityContribution",
    "IdentityOutcome",
    "IdentityProvider",
    "LinkRefused",
    "LauncherIdentityProvider",
    "LinkedIdentities",
    "NoAuthProvider",
    "Principal",
    "Rejected",
    "Resolved",
    "UserDirectory",
    "dev_principal",
    "get_principal",
    "linked_identities",
    "no_auth_enabled",
    "no_auth_installed",
    "resolve_linked_identity",
    "sign_in_description",
    "user_directory",
]


async def get_principal(request: Request) -> Principal:
    """The FastAPI dependency every protected route resolves its caller through.

    Walks ``app.state.identity_providers`` in order and returns the first :class:`Resolved`
    principal. A :class:`Rejected` outcome ends the walk immediately — see
    :mod:`rb2.core.identity` for why that is the load-bearing part. Falling off the end means
    nothing recognized the caller: 401.
    """
    for provider in getattr(request.app.state, "identity_providers", ()):
        match await provider.resolve(request):
            case Resolved() as resolved:
                # Whoever recognised the caller, Ragbits's record of the account has the last word
                # (ADR 0222): one store for every contributor and every path.
                state = request.app.state
                held = await apply_account_authority(
                    getattr(state, "scope_source", None), resolved, getattr(state, "db", None)
                )
                match held:
                    case Resolved(principal=principal):
                        return principal
                    case Rejected(detail=detail, status_code=status_code):
                        raise HTTPException(status_code=status_code, detail=detail)
            case Rejected(detail=detail, status_code=status_code):
                raise HTTPException(status_code=status_code, detail=detail)
            case Absent():
                continue
            case unexpected:
                # An unmatched `match` falls through silently, and that is the one way the
                # three-valued outcome could be defeated after all this: a provider returning
                # `None` — the very shape this type exists to outlaw — would match no case, the
                # loop would move on, and with the escape hatch installed the caller would be
                # handed the dev principal. Refuse loudly instead. A provider is code the operator
                # installed, so this is a bug to fix at boot, not a request to answer.
                raise TypeError(
                    f"{type(provider).__name__}.resolve returned {unexpected!r}, which is not an "
                    "IdentityOutcome (Resolved, Absent or Rejected)"
                )
    raise HTTPException(status_code=401, detail="Not authenticated")


class LauncherIdentityProvider:
    """The launcher's instance-bound assertion is the browser's authentication credential."""

    async def resolve(self, request: Request) -> IdentityOutcome:
        from rb2.config import default_tenant

        from .launcher import launcher_claims

        if not request.headers.get("x-ragbits-user-token"):
            if request.headers.get("authorization") or request.cookies.get("session_id"):
                return Rejected("Authenticate through the launcher")
            return Absent()
        try:
            claims = launcher_claims(request, "application-user", header="x-ragbits-user-token")
            identity = claims.get("identity")
            if not isinstance(identity, dict):
                raise ValueError("missing identity")
            user_id, session_id = identity.get("user_id"), identity.get("session_id")
            if not isinstance(user_id, str) or not user_id or not isinstance(session_id, str):
                raise ValueError("invalid identity")
            permissions = identity.get("permissions", {})
            if not isinstance(permissions, dict):
                raise ValueError("invalid permissions")

            def grants(effect: str) -> list[str]:
                entries = permissions.get(effect, [])
                if not isinstance(entries, list):
                    raise ValueError("invalid permissions")
                result = []
                for entry in entries:
                    if (
                        not isinstance(entry, dict)
                        or not isinstance(entry.get("permission"), str)
                        or entry.get("projects") is not None
                    ):
                        raise ValueError("permissions must be filtered to this project")
                    result.append(entry["permission"])
                return result

            role = identity.get("console_role")
            email = identity.get("email")
            tenant_key = identity.get("tenant_key")
            if tenant_key is None:
                tenant_key = default_tenant()
            if not isinstance(tenant_key, str) or not tenant_key:
                raise ValueError("invalid tenant")
            if role is not None and not isinstance(role, str):
                raise ValueError("invalid role")
            if email is not None and not isinstance(email, str):
                raise ValueError("invalid email")
            return Resolved(
                Principal(
                    user_id=user_id,
                    tenant_key=tenant_key,
                    email=email,
                    email_verified=identity.get("email_verified") is True,
                    application_session_id=session_id or None,
                    console_permissions=grants("allow"),
                    console_denies=grants("deny"),
                    console_role=role,
                )
            )
        except (HTTPException, ValueError):
            return Rejected("Invalid launcher user assertion")
