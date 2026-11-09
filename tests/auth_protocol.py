"""Exercise retained issuer adapters directly, without mounting application browser login routes."""

from __future__ import annotations

from dataclasses import asdict
from functools import partial

import httpx
from fastapi import Depends
from launcher_credential import signed_user_headers
from rb2.auth.registry import SignInCompleted
from rb2.auth.session_store import AuthSessionStore
from rb2.serve.identity import Principal, get_principal


def principal_route(app):
    @app.get("/test/principal")
    async def principal(person: Principal = Depends(get_principal)):
        return asdict(person)


def start_provider(client, provider: str, *, nonce: str = "test-nonce", state: str = "test-state") -> dict:
    adapter = client.app.state.extension_states["auth"].registry.by_name(provider)
    url = client.portal.call(partial(adapter.start, client.app.state.db, state=state, nonce=nonce))
    return {"authorize_url": url, "state": state, "nonce": nonce}


def complete_provider(client, provider: str, *, nonce: str = "test-nonce") -> httpx.Response:
    client.headers.pop("x-ragbits-user-token", None)
    adapter = client.app.state.extension_states["auth"].registry.by_name(provider)
    outcome = client.portal.call(partial(adapter.complete, client.app.state.db, code="the-code", nonce=nonce))
    if isinstance(outcome, SignInCompleted):
        store = AuthSessionStore(client.app.state.db)
        tenant = client.portal.call(store.account_tenant, outcome.user.user_id)
        client.headers.update(
            signed_user_headers(
                outcome.user.user_id,
                tenant,
                session_id=outcome.session_id,
                email=outcome.user.email,
            )
        )
        return httpx.Response(302, headers={"location": "/"})
    return httpx.Response(
        outcome.status_code or (400 if outcome.reason == "exchange" else 401),
        json={"detail": outcome.message or "Sign-in refused"},
    )
