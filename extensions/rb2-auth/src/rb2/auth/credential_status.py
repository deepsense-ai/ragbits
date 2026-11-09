"""Whether the signed-in person's credential with a provider still serves the application.

An application that keeps a provider's refresh token for work done while the person is away —
scheduled runs, background jobs — has to tell the browser when that token is gone, so the UI can
offer to reconnect. What the credential's state *is* only the application knows (it holds the
token), so this module is the route and the application is the answer: ``auth(credential_status=...)``
is asked for the signed-in principal and the provider's name, and whatever it says is what the
browser reads.

Reconnecting is a sign-in started again. Behind the launcher that costs the person one consent
screen and nothing else: every Google sign-in the launcher runs carries
``access_type=offline&prompt=consent`` (``launcher/ragbits/src/console_oidc.rs``), so Google issues a
fresh refresh token and it reaches ``on_login`` with the new session (ADR 0154).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from rb2.ext import Principal
from rb2.ext.http import get_principal

#: The application's answer: a JSON object the browser reads (``{"offline_access": false}``, say),
#: or ``None`` when this application holds no credential of that provider's for anyone.
CredentialStatus = Callable[[Principal, str], Awaitable["dict[str, Any] | None"]]

#: Asked by the browser for the signed-in person; ``{provider}`` names the issuer as the sign-in
#: registry does (``google``).
STATUS_PATH = "/api/auth/credentials/{provider}/status"


def credential_status_router(credential_status: CredentialStatus | None) -> APIRouter:
    """The status route. With no callback every provider is unknown here: 404, not a guess."""
    router = APIRouter()

    @router.get(STATUS_PATH)
    async def status(provider: str, principal: Principal = Depends(get_principal)) -> JSONResponse:
        report = await credential_status(principal, provider) if credential_status is not None else None
        if report is None:
            raise HTTPException(status_code=404, detail="No credential status for that provider")
        # Never cached: the answer changes the moment a token is revoked or renewed, and a stale
        # "connected" is exactly the screen this route exists to prevent.
        return JSONResponse(content=report, headers={"Cache-Control": "no-store"})

    return router
