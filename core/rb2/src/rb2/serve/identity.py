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

__all__ = [
    "Absent",
    "DirectoryUser",
    "IdentityContribution",
    "IdentityOutcome",
    "IdentityProvider",
    "LinkRefused",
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
            case Resolved(principal=principal):
                return principal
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
