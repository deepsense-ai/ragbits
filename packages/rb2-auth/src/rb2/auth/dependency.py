"""``get_principal`` — the single FastAPI dependency every protected route resolves the caller
through: ``Authorization: Bearer <embed-token>`` first (the embedded-widget case), then the
``session_id`` cookie (the logged-in browser case). Neither present falls back to a synthetic dev
principal only when ``RAGBITS_AUTH_DISABLED`` is set — logged once, loudly, at app startup, never a
silent default.

A bearer token that fails verification, or a cookie that fails session validation, 401s immediately
rather than falling through to the next mechanism or the dev escape hatch — a presented-but-invalid
credential is a signal worth surfacing, not silently ignoring.
"""

from __future__ import annotations

import logging

from fastapi import HTTPException, Request

from .config import auth_disabled, default_tenant, default_user, embed_signing_secret
from .embed_tokens import verify_embed_token
from .session_store import AuthSessionStore
from .types import Principal

logger = logging.getLogger(__name__)

_BEARER_PREFIX = "bearer "


async def get_principal(request: Request) -> Principal:
    auth_header = request.headers.get("authorization")
    if auth_header and auth_header.lower().startswith(_BEARER_PREFIX):
        token = auth_header[len(_BEARER_PREFIX) :].strip()
        secret = embed_signing_secret()
        principal = verify_embed_token(token, secret) if secret else None
        if principal is None:
            raise HTTPException(status_code=401, detail="Invalid or expired embed token")
        return principal

    session_id = request.cookies.get("session_id")
    if session_id:
        auth_config = getattr(request.app.state, "auth_config", None)
        if auth_config is None:
            raise HTTPException(status_code=401, detail="Auth is not configured on this server")
        backend = auth_config.backend(request.app.state.db)
        response = await backend.validate_session(session_id)
        if not (response.success and response.user):
            raise HTTPException(status_code=401, detail="Invalid or expired session")
        user = response.user
        roles, disabled = await AuthSessionStore(request.app.state.db).get_user_access(user.user_id)
        if disabled:
            raise HTTPException(status_code=403, detail="User access is disabled")
        tenant_key = str(user.metadata.get("tenant_key") or user.user_id)
        return Principal(
            user_id=user.user_id,
            tenant_key=tenant_key,
            email=user.email,
            email_verified=bool(user.metadata.get("verified_email")),
            groups=sorted(set(user.groups + roles)),
        )

    if auth_disabled():
        # Honors RAGBITS_TENANT_ID/RAGBITS_USER_ID (default_tenant()/default_user()) rather than
        # fixed literals, so tests/local dev that monkeypatch a per-run tenant/user id keep
        # working under the escape hatch.
        return Principal(user_id=default_user(), tenant_key=default_tenant())

    raise HTTPException(status_code=401, detail="Not authenticated")
