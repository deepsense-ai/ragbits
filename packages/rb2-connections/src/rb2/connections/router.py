"""``/api/connections/*`` — the connections routes, dispatched entirely through the
``CredentialResolver``/``Connectable`` protocols (see ``connections/base.py``). Nothing here knows
about Google, Slack, or any other provider — that lives in each connection's resolver.

* ``GET  /api/connections`` — per-user status for every declared connection (requires a principal).
* ``GET  /api/connections/{id}/authorize`` — begin a connection's step-up flow (requires a
  principal — this is *not* login, the caller must already be signed in). 404s if the connection's
  resolver isn't ``Connectable`` (nothing to authorize). Returns the resolver's authorize URL for
  the frontend to open in a popup.
* ``GET  /api/connections/callback`` — the shared OAuth2 redirect target for every ``Connectable``
  connection. Deliberately *not* behind ``get_principal``: it's a top-level browser navigation
  inside the popup, so it trusts the CSRF *state* row (bound to ``scope_key``/``connection_id`` at
  authorize time) as the authorization check, never a client-supplied value — the state row is also
  how this route learns which connection (and thus which resolver) a given callback belongs to,
  since the provider's redirect carries neither. Renders a tiny page that posts the result to the
  opener and closes.
* ``DELETE /api/connections/{id}`` — forget a grant (requires a principal).

Connections require base auth to be configured; they are **not** supported under
``RAGBITS_AUTH_DISABLED``, enforced unconditionally by the router-level
:func:`_reject_if_auth_disabled` dependency below — not just as a side effect of a resolver's own
credential check failing. Without that separate, explicit check, a server running with auth disabled
*and* real provider credentials configured would let every anonymous caller share the one synthetic
``user_id="dev"`` principal's connection grants: whoever completed a real consent screen would have
their access exposed to every other visitor.
"""

from __future__ import annotations

import json
import logging
from html import escape as html_escape
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from rb2.auth.config import allowed_origins, auth_disabled, validate_return_to
from rb2.auth.dependency import get_principal
from rb2.auth.types import Principal

from .base import Connectable, ConnectionSpec
from .store import ConnectionGrantStore

logger = logging.getLogger(__name__)


def _reject_if_auth_disabled() -> None:
    """Router-level dependency: 503 every connections route when auth is disabled, regardless of
    whether real provider credentials also happen to be configured (see the module docstring for
    why this must be independent of any per-resolver check)."""
    if auth_disabled():
        raise HTTPException(
            status_code=503,
            detail="Connections require real authentication (RAGBITS_AUTH_DISABLED is set)",
        )


router = APIRouter(
    prefix="/api/connections",
    tags=["connections"],
    dependencies=[Depends(_reject_if_auth_disabled)],
)


def _catalog(request: Request) -> dict[str, ConnectionSpec]:
    return getattr(request.app.state, "connections", None) or {}


def _connection_or_404(request: Request, connection_id: str) -> ConnectionSpec:
    spec = _catalog(request).get(connection_id)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"Unknown connection: {connection_id!r}")
    return spec


def _scope_key(spec: ConnectionSpec, principal: Principal) -> str:
    return spec.resolver.scope_key_for(user_id=principal.user_id, tenant_id=principal.tenant_key)


# ------------------------------------------------------------------
# Response models
# ------------------------------------------------------------------


class ConnectionStatus(BaseModel):
    id: str
    display_name: str
    description: str | None
    connected: bool
    # Whether this connection has an interactive consent flow at all — i.e. whether the authorize and
    # disconnect routes exist for it (both 404 for a resolver that isn't ``Connectable``, e.g. a static
    # API key). Without this the widget cannot tell, and renders a Connect/Disconnect button that the
    # API then refuses.
    connectable: bool


class ConnectionsListResponse(BaseModel):
    connections: list[ConnectionStatus]


class ConnectionAuthorizeResponse(BaseModel):
    authorize_url: str
    state: str


# ------------------------------------------------------------------
# Routes
# ------------------------------------------------------------------


@router.get("", response_model=ConnectionsListResponse)
async def list_connections(request: Request, principal: Principal = Depends(get_principal)) -> ConnectionsListResponse:
    """Per-user connected/disconnected status for every declared connection.

    Unlike ``/api/config`` (unauthenticated, catalog-only), this requires a principal and reflects
    the caller's real state — hence a DB round trip per call.

    "Connected" means *the resolver can currently produce a credential*, not merely "a grant row
    exists". Those differ exactly when a grant has been revoked upstream (the user removed access at
    the provider): the row survives, but every refresh of it fails, so a grant-exists check would
    light the panel green while the agent silently loses the tools on every turn. Asking the resolver
    is what an agent turn does anyway (``resolve_connected_tools``), so the panel now agrees with it.

    It is nearly free while a token is valid — ``resolve`` hands the stored one back by a dict read —
    and only makes a token round trip once it has expired, which is precisely the case a grant-exists
    check gets wrong. Two honest costs follow from that, and they are the reason this endpoint is not a
    pure read: the refreshed token is **persisted** (so a healthy connection heals itself here rather
    than on the next turn), and with several *expired* connections this makes several **sequential**
    provider round trips before responding. Both are bounded by the number of declared connections.
    """
    catalog = _catalog(request)
    store = ConnectionGrantStore(request.app.state.db)
    statuses: list[ConnectionStatus] = []
    for spec in catalog.values():
        scope_key = _scope_key(spec, principal)
        connectable = isinstance(spec.resolver, Connectable)
        try:
            # A non-interactive resolver (e.g. a static API key) has no grant row at all — it is
            # asked with `None` and answers from its own configuration.
            grant = await store.get_grant(scope_key, spec.id) if connectable else None
            credential = await spec.resolver.resolve(grant, store=store, scope_key=scope_key, connection_id=spec.id)
            connected = credential is not None
        except Exception:
            # Reading this one grant can fail for reasons the caller never asked about — e.g. it
            # was encrypted with a since-rotated/removed RAGBITS_CONNECTION_ENCRYPTION_KEY (see
            # ConnectionGrantStore._decode). That must degrade this one connection to
            # "disconnected," never take down the whole list for every other connection.
            logger.exception("Could not determine connected status for %s (%s)", spec.id, scope_key)
            connected = False
        statuses.append(
            ConnectionStatus(
                id=spec.id,
                display_name=spec.display_name,
                description=spec.description,
                connected=connected,
                connectable=connectable,
            )
        )
    return ConnectionsListResponse(connections=statuses)


@router.get("/{connection_id}/authorize", response_model=ConnectionAuthorizeResponse)
async def authorize_connection(
    connection_id: str,
    request: Request,
    return_to: str | None = None,
    principal: Principal = Depends(get_principal),
) -> ConnectionAuthorizeResponse:
    """Begin a connection's step-up flow for the signed-in caller. 404s if the connection's resolver
    doesn't implement ``Connectable`` — there is no interactive flow to begin."""
    spec = _connection_or_404(request, connection_id)
    if not isinstance(spec.resolver, Connectable):
        raise HTTPException(status_code=404, detail=f"Connection {connection_id!r} has no interactive authorize flow")
    scope_key = _scope_key(spec, principal)
    store = ConnectionGrantStore(request.app.state.db)
    try:
        authorize_url, state = await spec.resolver.begin_authorize(
            scope_key=scope_key, connection_id=connection_id, store=store
        )
    except Exception as exc:
        # A resolver misconfiguration (e.g. an OAuth2Resolver for a non-Google provider missing
        # its client_id/client_secret) must surface as a clean, actionable error — never a raw
        # 500 with an internal traceback.
        logger.error("Connection %s authorize failed: %s", connection_id, exc)
        raise HTTPException(status_code=503, detail=f"Connection {connection_id!r} is not available") from exc
    await store.save_oauth_state(
        state, scope_key=scope_key, connection_id=connection_id, return_to=validate_return_to(return_to)
    )
    return ConnectionAuthorizeResponse(authorize_url=authorize_url, state=state)


@router.get("/callback")
async def connection_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> HTMLResponse:
    """The shared OAuth2 redirect target for every ``Connectable`` connection. Renders a page that
    posts the result to the opener window and closes. Authorization comes from the single-use
    ``state`` row, never a client-supplied value."""
    if not state:
        # No state to verify who this callback is for — don't touch any grant.
        return _popup_result_response(
            connection_id=None, ok=False, origin=None, reason="This connection link is missing its security token."
        )

    connection_id: str | None = None
    origin: str | None = None
    scope_key: str | None = None
    try:
        store = ConnectionGrantStore(request.app.state.db)
        consumed = await store.consume_oauth_state(state)
        if consumed is None:
            # Single-use and short-lived: already consumed, or the consent screen took longer than
            # the state's TTL. Both are retryable, and saying so is the whole point of the message.
            return _popup_result_response(
                connection_id=None,
                ok=False,
                origin=None,
                reason=(
                    "This connection link has expired or was already used. Close this window and click Connect again."
                ),
            )
        scope_key, connection_id, return_to = consumed
        origin = _safe_post_origin(return_to)

        spec = _catalog(request).get(connection_id)
        if spec is None or not isinstance(spec.resolver, Connectable):
            # Connection was undeclared/reconfigured between authorize and callback.
            return _popup_result_response(
                connection_id=connection_id,
                ok=False,
                origin=origin,
                reason="This connection is no longer available on the server.",
            )

        ok = await spec.resolver.handle_callback(
            code=code, error=error, scope_key=scope_key, connection_id=connection_id, store=store
        )
    except Exception:
        # Any unexpected failure (a transient DB error, a malformed provider response) still renders a
        # graceful page instead of a raw framework error — every anticipated failure above already
        # does; this is the catch-all for everything else.
        logger.exception("Connection callback failed unexpectedly (connection=%s)", connection_id)
        return _popup_result_response(
            connection_id=connection_id, ok=False, origin=origin, reason="Something went wrong on the server."
        )

    reason = None if ok else "The connection was declined, or the provider rejected it. You can try again."
    return _popup_result_response(connection_id=connection_id, ok=ok, origin=origin, reason=reason)


@router.delete("/{connection_id}")
async def disconnect_connection(
    connection_id: str, request: Request, principal: Principal = Depends(get_principal)
) -> dict[str, bool]:
    """Forget this scope's grant for a connection. 404s for a non-``Connectable`` resolver, exactly as
    ``authorize`` does: a connection with no consent flow has no grant to forget either, and the same
    question ("is this connection interactive?") must not get two different answers."""
    spec = _connection_or_404(request, connection_id)
    if not isinstance(spec.resolver, Connectable):
        raise HTTPException(status_code=404, detail=f"Connection {connection_id!r} has nothing to disconnect")
    scope_key = _scope_key(spec, principal)
    deleted = await ConnectionGrantStore(request.app.state.db).delete_grant(scope_key, connection_id)
    return {"success": deleted}


# ------------------------------------------------------------------
# Popup callback page
# ------------------------------------------------------------------


def _safe_post_origin(return_to: str | None) -> str | None:
    """Resolve a safe ``targetOrigin`` for ``postMessage`` from the stored ``return_to``.

    ``return_to`` was already allowlist-validated at authorize time (:func:`validate_return_to`), but
    that also accepts a **same-origin relative path**, which carries no origin to post to — as does its
    being absent entirely. In either case we cannot name a safe target, so we post nothing and let the
    panel's ``popup.closed`` poll trigger the refetch instead. Never falls back to ``"*"``.
    """
    if not return_to:
        return None
    parsed = urlparse(return_to)
    if not parsed.scheme or not parsed.netloc:
        return None
    origin = f"{parsed.scheme}://{parsed.netloc}"
    return origin if origin in allowed_origins() else None


def _popup_result_response(
    *, connection_id: str | None, ok: bool, origin: str | None, reason: str | None = None
) -> HTMLResponse:
    """Render the popup's result page. Posts a typed result to the opener only when a safe target
    origin is known (never ``"*"``).

    A success closes itself immediately. A **failure stays open and says why**: it is otherwise a
    window that silently vanishes, leaving the panel to report "not connected" with no explanation —
    and the most common failure, an expired CSRF state (10 minutes; a slow consent screen is enough),
    is one the user can simply retry. The opener is still notified either way, so the panel refreshes.
    """
    if origin is not None:
        message = json.dumps(
            {"type": "ragbits:connection-result", "connectionId": connection_id, "ok": ok, "reason": reason}
        )
        post = f"window.opener && window.opener.postMessage({message}, {json.dumps(origin)});"
    else:
        post = ""
    close = "window.close();" if ok else ""
    body = "<p>You can close this window.</p>" if ok else f"<p>{html_escape(reason or 'Connection failed.')}</p>"
    html = (
        "<!doctype html><html><head><meta charset='utf-8'><title>Connecting…</title></head>"
        f"<body><script>{post}{close}</script>{body}</body></html>"
    )
    return HTMLResponse(content=html)
