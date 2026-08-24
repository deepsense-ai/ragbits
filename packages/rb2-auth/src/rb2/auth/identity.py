"""What this package contributes to :mod:`rb2.serve.identity`: two ways to recognize a caller.

An embedded widget presents ``Authorization: Bearer <embed-token>``; a signed-in browser presents
the ``session_id`` cookie. Bearer is checked first — the widget case is stateless and cheap, and a
page that sends both means the host minted a token for a specific user, which is more specific
than whatever session the browser happens to be carrying.

This replaced a hand-written ``get_principal`` that walked the same two mechanisms and then fell
back to the dev principal. The walk is core's now; what is left here is the two mechanisms, each
answering only for itself. The rule that survived the move intact — and the reason
:class:`~rb2.serve.identity.Rejected` exists — is that a credential which is *presented and invalid*
never falls through to the next mechanism.
"""

from __future__ import annotations

from fastapi import Request
from rb2.serve.identity import Absent, IdentityOutcome, Principal, Rejected, Resolved

from .config import embed_signing_secret
from .embed_tokens import verify_embed_token
from .session_store import AuthSessionStore

_BEARER_PREFIX = "bearer "


class EmbedTokenProvider:
    """The embedded-widget handoff: a short-lived HMAC token the host's own backend minted.

    Stateless by design — no session row, no database read — which is what lets the widget work on
    a third-party page that cannot run the OAuth2 redirect flow (see :mod:`rb2.auth.embed_tokens`).
    """

    async def resolve(self, request: Request) -> IdentityOutcome:
        header = request.headers.get("authorization")
        if not header or not header.lower().startswith(_BEARER_PREFIX):
            return Absent()
        secret = embed_signing_secret()
        principal = verify_embed_token(header[len(_BEARER_PREFIX) :].strip(), secret) if secret else None
        if principal is None:
            # Also covers "this server has no embed secret configured": someone presented a bearer
            # token, and we cannot say it is good, so it is not.
            return Rejected("Invalid or expired embed token")
        return Resolved(principal)


class SessionCookieProvider:
    """The signed-in browser: a ``session_id`` cookie issued by the OAuth2 callback."""

    async def resolve(self, request: Request) -> IdentityOutcome:
        session_id = request.cookies.get("session_id")
        if not session_id:
            return Absent()
        auth_config = getattr(request.app.state, "auth_config", None)
        if auth_config is None:
            return Rejected("Auth is not configured on this server")
        response = await auth_config.backend(request.app.state.db).validate_session(session_id)
        if not (response.success and response.user):
            return Rejected("Invalid or expired session")
        user = response.user
        roles, disabled = await AuthSessionStore(request.app.state.db).get_user_access(user.user_id)
        if disabled:
            # A real, validly-signed session belonging to someone an administrator switched off.
            # 403 rather than 401: the credential is fine, the person is not, and a client that
            # retries the login flow will only arrive back here.
            return Rejected("User access is disabled", status_code=403)
        return Resolved(
            Principal(
                user_id=user.user_id,
                # Decided once, at authentication time (see backends.derive_tenant_key) — never
                # re-derived here from a claim that may since have changed.
                tenant_key=str(user.metadata.get("tenant_key") or user.user_id),
                email=user.email,
                email_verified=bool(user.metadata.get("verified_email")),
                groups=sorted(set(user.groups + roles)),
            )
        )
