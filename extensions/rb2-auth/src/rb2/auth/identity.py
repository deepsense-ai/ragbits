"""What this package contributes to :mod:`rb2.serve.identity`: two ways to recognize a caller.

An embedded widget presents ``Authorization: Bearer <embed-token>``; a signed-in browser presents
the ``session_id`` cookie. Bearer is checked first — the widget case needs no login round trip of
its own, and a page that sends both means the host minted a token for a specific user, which is
more specific than whatever session the browser happens to be carrying.

This replaced a hand-written ``get_principal`` that walked the same two mechanisms and then fell
back to the dev principal. The walk is core's now; what is left here is the two mechanisms, each
answering only for itself. The rule that survived the move intact — and the reason
:class:`~rb2.serve.identity.Rejected` exists — is that a credential which is *presented and invalid*
never falls through to the next mechanism.

**Recognizing a caller and admitting them are separate questions**, and only the first differs
between the two mechanisms. Whether this project still admits the person is ``auth/users``' answer
and it is the same either way, so both providers end in :func:`_with_project_access` rather than
each carrying its own copy of the rule — which is how the bearer path came to be missing it.
"""

from __future__ import annotations

import logging
from dataclasses import replace

from fastapi import Request
from rb2.serve.identity import Absent, IdentityOutcome, Principal, Rejected, Resolved

from .config import embed_signing_secret
from .embed_tokens import verify_embed_token
from .providers import claim_is_true
from .session_store import AuthSessionStore, session_store

logger = logging.getLogger(__name__)

_BEARER_PREFIX = "bearer "


async def _with_project_access(request: Request, principal: Principal) -> IdentityOutcome:
    """Apply this project's own record of the user — the operator-managed half of who they are.

    Shared by both providers on purpose. Authenticating a caller and deciding whether this project
    still admits them are separate questions, and the second one has the same answer however the
    first was answered: an operator who disables someone means it for every credential they hold.
    Each provider having its own copy of that rule is how the rule ends up on only one of them.

    ``disabled`` refuses outright, so a revocation lands on the next request rather than whenever
    the caller's session or token happens to expire.

    This function is the **sole writer of** ``Principal.roles`` (ADR 0073), and that is what makes
    the field worth trusting for a decision: whatever the caller's identity provider said, the roles
    on the resolved principal are the ones this project's administrator recorded and nothing else.
    Roles keep merging into ``groups`` as well, unchanged — that is where an agent has always read
    them, and the copy runs in the safe direction, since it cannot put an IdP's group name into
    ``roles``.
    """
    roles, disabled = await AuthSessionStore(request.app.state.db).get_user_access(principal.user_id)
    if disabled:
        # A real, valid credential belonging to someone an administrator switched off. 403 rather
        # than 401: the credential is fine, the person is not, and a client that retries the login
        # flow will only arrive back here.
        return Rejected("User access is disabled", status_code=403)
    if not roles:
        # `roles` is still assigned — sole-writer has to mean *overwrites*, or a principal that
        # arrived carrying roles (a provider bug, a third-party identity provider filling in a field
        # that is not its to fill) keeps them for the whole request, precisely in the case the
        # directory says the user is entitled to none.
        #
        # `groups`, though, is handed back exactly as it arrived. Folding it through
        # `sorted(set(...))` here too would be tidier and is wrong: an unroled user's group order is
        # the identity provider's, this function has no business normalising it, and the whole
        # premise of adding `roles` is that nothing observable about `groups` changes.
        return Resolved(replace(principal, roles=[]))
    return Resolved(replace(principal, roles=roles, groups=sorted(set(principal.groups + roles))))


class EmbedTokenProvider:
    """The embedded-widget handoff: a short-lived HMAC token the host's own backend minted.

    No session row and no login round trip of its own, which is what lets the widget work on a
    third-party page that cannot run the OAuth2 redirect flow (see :mod:`rb2.auth.embed_tokens`).

    It is not, however, the whole authorization answer. The token says the host authenticated this
    user at mint time and nothing about now, so this provider still reads the project's own
    ``auth/users`` record on every request. Skipping that — as it originally did — left an
    operator's revocation with no effect on an embedded widget until the host stopped minting,
    which is a delay, not a revocation. It costs one indexed point read.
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
        return await _with_project_access(request, principal)


class SessionCookieProvider:
    """The signed-in browser: a ``session_id`` cookie, issued by whichever provider signed them in.

    Reads ``auth/sessions`` directly rather than routing through ``auth_config.backend(...)``. The
    session row is not Google's — the OAuth2 callback and the local password login write the same
    row (see :func:`rb2.auth.backends.new_session`) and only differ in how they decided to write
    it, which is over by the time a cookie comes back. Going through the OAuth2 backend meant a
    server with password sign-in but no Google client had ``auth_config is None`` and rejected every
    valid session it had just issued: signed in, then 401 on the next request.
    """

    async def resolve(self, request: Request) -> IdentityOutcome:
        session_id = request.cookies.get("session_id")
        if not session_id:
            return Absent()
        try:
            session = await session_store(request.app).get_session(session_id)
        except Exception:
            # Reported as unavailable rather than as a bad session, which is what the OAuth2
            # backend's `validate_session` used to fold this into. A storage blip is not a reason
            # to tell every signed-in browser its cookie is invalid — that reads as a mass sign-out
            # and sends everyone back through a login that will fail the same way.
            logger.exception("Session lookup failed")
            return Rejected("Session storage is unavailable", status_code=503)
        if session is None:
            return Rejected("Invalid or expired session")
        user = session.user
        return await _with_project_access(
            request,
            Principal(
                user_id=user.user_id,
                # Decided once, at authentication time (see OAuth2Provider.tenant_key_for) — never
                # re-derived here from a claim that may since have changed.
                tenant_key=str(user.metadata.get("tenant_key") or user.user_id),
                email=user.email,
                email_verified=claim_is_true(user.metadata.get("verified_email")),
                groups=list(user.groups),
            ),
        )
